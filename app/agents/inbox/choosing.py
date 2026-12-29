"""Jane finds out what the customer wants before she writes an order, the way a good shop attendant would.

"I need a bag" is a need, not an order: when several things fit, she shows them or asks one question to
narrow them down; when one is picked, she reads it back with its price and asks before putting the order
together. Everything she says here comes from the shop's own catalog."""
from __future__ import annotations

from typing import Optional

from app.agents.catalog import ai_tools, availability, embeddings
from app.agents.catalog.items import effective_price
from app.agents.catalog.models import CatalogError

SHOW_ALL = 4          # up to this many, she shows them all and asks which
LOOK_AT = 12          # past SHOW_ALL she asks one question to narrow them, from what differs between these
SOURCE_ID = "catalog:choose"

STAY_HONEST = ("Use only these catalog details. If they ask about something the details don't say (material, size, what's "
               "inside, how it's used), say you'll check with the team and come back to them here; never guess. ")
NOT_YET = "Do not start an order, give an order number, read back a total or ask them to reply yes yet."


def their_words(text: str, history: list[dict]) -> str:
    """What the customer themselves has said lately: the latest message and the three before it."""
    said = [m["text"] for m in history[-8:] if m.get("direction") == "inbound"][-3:]
    return " ".join(said + ([text] if text not in said else []))


def jane_last(history: list[dict]) -> str:
    """The last thing the shop said, where items were just offered or read back."""
    return next((m["text"] or "" for m in reversed(history) if m.get("direction") == "outbound"), "")


async def unclear(db, workspace_id: str, item: dict, text: str, words: str, last: str, also: frozenset = frozenset()) -> bool:
    """True when the customer hasn't actually said this item: their words fit another item at least as
    well, and the shop didn't just name it to them (so "the second one" after a list is a real pick).
    The latest message counts first, so "the hoodie" after talking about shoes is the hoodie; items in
    `also` are ordered alongside it and are no rival."""
    if item["name"].lower() in (last or "").lower():
        return False
    for said in (text, words):
        mine, best_other = 0, 0
        for score, other in await ai_tools.scored(db, workspace_id, said):
            strength = int(score)                   # the fraction is description words: not a reason to pick one
            if other["_id"] == item["_id"]:
                mine = strength
            elif other["_id"] not in also:
                best_other = max(best_other, strength)
        if mine > best_other:
            return False
    return True


async def _look(db, workspace_id: str, item: dict) -> Optional[dict]:
    try:
        res = await availability.check(db, workspace_id, item["_id"])
    except CatalogError:
        return None
    price, currency = effective_price(item)
    rows = res.get("variants") or []
    return {"item": item, "price": price, "currency": currency, "available": bool(res["available"]) and not res.get("stale"),
            "options": [r["name"] for r in rows if r["available"]], "sold_out": [r["name"] for r in rows if not r["available"]],
            "attributes": [r.get("attributes") or {} for r in rows if r["available"]], "confirm": bool(res.get("requires_confirmation"))}


def _line(row: dict) -> str:
    item = row["item"]
    price = ai_tools.money(row["price"], row["currency"]) if row["price"] is not None else "price on request"
    out = f"{item['name']}, {price}"
    if row["options"]:
        out += f" (in stock: {', '.join(row['options'][:6])})"
    if not row["available"]:
        out += " (not available right now)"
    about = (item.get("description") or "").strip().replace("\n", " ")
    return out + (f". About it: {about[:160]}" if about else "")


def _photo(row: dict) -> dict:
    """The item as its own catalog source, so its photo can go with the reply."""
    from .pictures import caption_for, item_pictures
    item, photos = row["item"], item_pictures(row["item"])
    return {"id": f"catalog:{item['_id']}", "label": f"Catalog · {item['name']}", "approved": True, "price_or_stock": False,
            "text": "CATALOG ITEM: " + _line(row) + (" Photo: the business's photo of this item can be sent with your reply (show_pictures)."
                                                     if photos else " Photo: none yet."),
            "item_id": item["_id"], "item_name": item["name"], "picture": photos[0] if photos else "", "caption": caption_for(item)}


def _differences(rows: list[dict]) -> str:
    prices = [r["price"] for r in rows if r["price"] is not None]
    currency = rows[0]["currency"]
    out = []
    if len(prices) > 1 and min(prices) != max(prices):
        out.append(f"price, from {ai_tools.money(min(prices), currency)} to {ai_tools.money(max(prices), currency)}")
    kinds = {}
    for r in rows:
        for attrs in r["attributes"]:
            for k, v in attrs.items():
                kinds.setdefault(k.lower(), set()).add(str(v))
    out += [f"{k} ({', '.join(sorted(v)[:5])})" for k, v in kinds.items() if len(v) > 1][:3]
    categories = {r["item"]["category"] for r in rows}
    if len(categories) > 1:
        out.append("type (" + ", ".join(sorted(categories)[:5]) + ")")
    return "; ".join(out)


async def _same_purpose(db, workspace_id: str, words: str, kept: str = "") -> list[dict]:
    """Nothing in the shop matches their words by name. Look by meaning instead: the shop may not carry
    the exact product (a brand it doesn't stock), but have others that do the same job. Offer those as
    alternatives, with their photos, and never as the thing they actually named."""
    sem = await embeddings.rank_by_query(db, workspace_id, words, limit=LOOK_AT)
    rows = [r for r in [await _look(db, workspace_id, i) for _, i in sem] if r]
    ready = [r for r in rows if r["available"]]
    if not ready:
        return []
    how = ("CLOSE MATCHES: the shop does NOT stock the exact thing they named, but these serve the same purpose: "
           + "; ".join(_line(r) for r in ready[:SHOW_ALL])
           + ". Open by telling them plainly you don't carry that exact one (do NOT say you'll 'check' or 'confirm' "
           "whether you have it — you already know you don't), then in the same breath offer these instead (send "
           "their photos), say in a few words how each fits what they're after, and ask which they'd like. Never say "
           "or imply it is the same brand or product they named, and never pretend it is identical. ")
    return [{"id": SOURCE_ID, "label": "Catalog · Same-purpose alternatives",
             "text": how + STAY_HONEST + NOT_YET + kept, "approved": True, "price_or_stock": False}] + \
        [_photo(r) for r in ready[:SHOW_ALL]]


async def choose_first(db, workspace_id: str, words: str, kept: str = "") -> list[dict]:
    """Sources for a customer who wants a kind of thing but hasn't picked one: what fits, and how to ask."""
    fits = [i for _, i in (await ai_tools.scored(db, workspace_id, words))[:LOOK_AT]]
    rows = [r for r in [await _look(db, workspace_id, i) for i in fits] if r]
    if not rows:
        return await _same_purpose(db, workspace_id, words, kept)
    ready = [r for r in rows if r["available"]] or rows
    if len(ready) == 1:
        how = (f"CHOOSING FIRST: the one thing the shop has that fits is {_line(ready[0])}. Show it in a sentence or two "
               "(send its photo if it has one) and ask if it's what they're looking for"
               + (", and which option they'd like" if ready[0]["options"] else "") + ". ")
    elif len(ready) <= SHOW_ALL:
        how = ("CHOOSING FIRST: the customer hasn't said which one they want, and these fit: "
               + "; ".join(_line(r) for r in ready)
               + ". Show them briefly, one line each with the name and price (send their photos), and ask which one they'd like. ")
    else:
        apart = _differences(ready)
        how = (f"CHOOSING FIRST: {len(ready)} things in the shop fit, for example "
               + "; ".join(_line(r) for r in ready[:6])
               + ". Don't list them all. Ask ONE short, friendly question to narrow it down"
               + (f", about what really differs between them: {apart}" if apart else ", such as what it's for or their budget")
               + ". Once they answer, show the best two or three. ")
    if not any(r["available"] for r in rows):
        how += "None of these can be sold right now: say so kindly and say the team can tell them when they're back. "
    return [{"id": SOURCE_ID, "label": "Catalog · Helping them choose", "text": how + STAY_HONEST + NOT_YET + kept,
             "approved": True, "price_or_stock": False}] + [_photo(r) for r in ready[:SHOW_ALL]]


async def picked(db, workspace_id: str, item: dict, said: str) -> list[dict]:
    """They chose this item: read it back with its price, sort out the option, then ask before ordering."""
    row = await _look(db, workspace_id, item)
    if not row:
        return []
    variant = await ai_tools._variant_named(db, workspace_id, item, said) if (row["options"] or row["sold_out"]) else None
    name = item["name"] + (f" ({variant['name']})" if variant else "")
    price = row["price"]
    if variant and variant.get("price") is not None:
        price = effective_price(item, variant)[0]
    money = ai_tools.money(price, row["currency"]) if price is not None else "price on request"
    if not row["available"]:
        alts = await ai_tools.alternatives(db, workspace_id, item)
        how = (f"CHOSEN BUT NOT AVAILABLE: {item['name']} can't be sold right now. Say so kindly"
               + (", and offer " + "; ".join(f"{a['name']} ({ai_tools.money(a['price'], a['currency'])})" for a in alts) if alts else "")
               + ". ")
    elif variant and variant["name"] in row["sold_out"]:
        how = (f"CHOSEN OPTION SOLD OUT: {name} is out of stock. Say so and offer the options in stock: "
               f"{', '.join(row['options'][:6])}. ")
    elif row["options"] and not variant:
        how = (f"CHOSEN: {item['name']}, {money}. It comes in options; ask which one they'd like. In stock: "
               f"{', '.join(row['options'][:8])}" + (f". Sold out: {', '.join(row['sold_out'][:4])}" if row["sold_out"] else "") + ". ")
    else:
        how = (f"CHOSEN: {name}, {money}. Read it back in one short sentence and ask if they'd like you to put the order "
               "together for them. ")
        if row["confirm"]:
            how += "The shop confirms this item before it's booked, so don't say it's held or reserved. "
    return [{"id": f"{SOURCE_ID}:{item['_id']}", "label": "Catalog · Their pick", "text": how + STAY_HONEST + NOT_YET,
             "approved": True, "price_or_stock": False}, _photo(row)]
