"""Buying by tapping, inside the chat: "Buy now" and "Add to bag" under a product, options to pick from, and
the button to the bag. A tap is answered straight from the catalog, with no AI and no waiting."""
from __future__ import annotations

import re
from typing import Optional

from app.agents.catalog import availability
from app.agents.catalog.items import effective_price, get_item, list_variants
from app.agents.catalog.models import CatalogError, utcnow
from app.agents.inbox import rich
from app.agents.orders import service as orders
from app.agents.orders.models import EDITABLE, MAX_LINES, ORDERS, OrderError, to_minor
from app.agents.orders.notify import _money
from app.core.primary_db import primary

from . import service as checkout, switches
from .links import checkout_link

BUY, ADD = "Buy now", "Add to bag"
# The shopping menu that travels under a bag, so a customer can keep going by tapping, never by typing a link.
MORE, VIEW, PAY, SHOP = "uri:more", "uri:bag", "uri:pay", "uri:shop"
NAV = [(MORE, "➕ Add more"), (VIEW, "🛒 View bag"), (PAY, "✅ Check out")]
_EMPTY = [(MORE, "➕ Add more"), (SHOP, "🛒 See all items")]
_ID = re.compile(r"^[\w-]{1,64}$")


async def switched_on(db, business_id: str) -> bool:
    return (await switches.read(db, business_id))["buttons"]


async def _shown(db, conv: dict) -> bool:
    """Buttons only where the customer could go on to buy: not while checkout is paused, or buying is off on this app."""
    on = await switches.read(db, conv["workspace_id"])
    return on["buttons"] and not switches.stopped(on, conv.get("platform", ""))


# ── what can be bought here ──────────────────────────────────────────────────

async def options(db, business_id: str, item_id: str) -> tuple[Optional[dict], list[dict]]:
    """The item and what can be bought of it right now: [{variant, price, currency}], one with no variant when it
    has no options. Empty when it's sold out, has no price, or is sold through the business's own link."""
    from app.agents.inbox.order_flow import bought_by_link
    try:
        item = await get_item(db, business_id, item_id)
    except CatalogError:
        return None, []
    if item["status"] != "active" or bought_by_link(item):
        return item, []
    variants = [v for v in await list_variants(db, business_id, item["_id"]) if v["status"] == "active"]
    out = []
    for variant in variants or [None]:
        price, currency = effective_price(item, variant)
        if price is None:
            continue
        try:
            have = await availability.check(db, business_id, item["_id"], (variant or {}).get("_id"), 1)
        except CatalogError:
            continue
        if have["available"] or have.get("slots"):
            out.append({"variant": variant, "price": price, "currency": currency})
    return item, out


async def for_pictures(db, conv: dict, pictures: list[dict]) -> dict[int, list[tuple[str, str]]]:
    """{position: buttons} for the product photos about to be sent, on the last photo of each item."""
    from app.agents.inbox import labels
    business_id = conv["workspace_id"]
    last = {p["item_id"]: i for i, p in enumerate(pictures) if p.get("item_id")}
    if not last or not await _shown(db, conv) or labels.blocks(await labels.quiet(db, business_id, conv), True):
        return {}
    out = {}
    for item_id, i in last.items():
        if (await options(primary(db), business_id, item_id))[1]:
            out[i] = [(f"uri:buy:{item_id}", BUY), (f"uri:add:{item_id}", ADD)]
    return out


# ── the bag ──────────────────────────────────────────────────────────────────

async def _bag(db, business_id: str, conversation_id: str) -> Optional[dict]:
    return await db[ORDERS].find_one({"business_id": business_id, "source": "onebox", "source_ref": conversation_id,
                                      "status": {"$in": list(EDITABLE)}}, sort=[("created_at", -1)])


async def _put(db, conv: dict, item: dict, variant: Optional[dict], more: bool, tap: str) -> dict:
    """Into the bag this chat already has, or a new one. more: tapping again adds another; "Buy now" twice doesn't."""
    business_id, cid = conv["workspace_id"], str(conv["_id"])
    raw = {"catalog_item_id": item["_id"], "variant_id": (variant or {}).get("_id"), "quantity": 1}
    for _ in range(4):
        bag = await _bag(db, business_id, cid)
        if not bag:
            made = await orders.create_order(db, business_id, {
                "source": "onebox", "source_ref": cid, "items": [raw],
                "customer": {"name": conv.get("display_name", ""), "channel": conv.get("platform", "")}}, "jane", idempotency_key=f"tap:{tap}")
            bag = await orders.send_quote(db, business_id, made["_id"], "jane")
            return bag
        if tap in (bag.get("taps") or []):
            return bag                                          # this very tap, handled before a restart
        new = await orders._snapshot_line(db, business_id, raw, utcnow())
        if new["currency"] != bag["currency"]:
            raise OrderError("One order can't mix currencies.", 409, "mixed_currency")
        lines = [dict(x) for x in bag["lines"]]
        same = next((x for x in lines if x["catalog_item_id"] == new["catalog_item_id"] and x.get("variant_id") == new["variant_id"]), None)
        if same is None:
            if len(lines) >= MAX_LINES:
                raise OrderError("The bag is full.", 409, "full")
            lines.append(new)
        elif more and same["quantity"] < checkout.MAX_PER_LINE:
            same["quantity"] += 1
            same["line_total"] = (same["unit_amount"] or 0) * same["quantity"]
        try:
            saved = await checkout._save(db, bag, {"lines": lines, "taps": [*(bag.get("taps") or []), tap][-30:],
                                                   **checkout._totals(bag, lines, bag["fees_total"])}, EDITABLE)
        except OrderError:
            continue                                            # Jane, the team or another tap got there first
        await orders._log(db, saved, "updated", checkout.ACTOR, {"fields": ["lines"]})
        return saved if saved["status"] == "awaiting_customer" else await orders.send_quote(db, business_id, saved["_id"], "jane")
    raise OrderError("The bag just changed.", 409, "changed")


# ── a tap ────────────────────────────────────────────────────────────────────

async def handle(db, conv: dict, message: dict, transport=None) -> Optional[dict]:
    """Answer a tap on one of our buttons. None when it isn't one, so Jane reads the message as usual."""
    from app.agents.inbox import labels
    parts = rich.tapped(message.get("button")).split(":")
    if len(parts) == 3 and parts[1] in ("got", "notgot") and _ID.match(parts[2]):
        return await _receipt(db, conv, parts[1], parts[2], str(message["_id"]))
    if len(parts) == 2 and parts[1] in ("more", "bag", "pay", "shop"):
        if labels.blocks(await labels.quiet(db, conv["workspace_id"], conv), True):
            return None
        return await _nav(primary(db), conv, parts[1], str(message["_id"]), transport)
    if len(parts) not in (3, 4) or parts[1] not in ("buy", "add") or not all(_ID.match(p) for p in parts[2:]):
        return None
    business_id = conv["workspace_id"]
    if labels.blocks(await labels.quiet(db, business_id, conv), True):
        return None
    db = primary(db)
    action, item_id, variant_id = parts[1], parts[2], parts[3] if len(parts) == 4 else ""
    item, ways = await options(db, business_id, item_id)
    tap, extras = str(message["_id"]), {}
    chosen = next((w for w in ways if (w["variant"] or {}).get("_id", "") == variant_id), None)
    name = item["name"] if item else "That"
    if not ways:
        text = f"Sorry, {name} just sold out. Would you like something similar?" if item else "Sorry, that one isn't for sale any more. What else can I help you find?"
    elif chosen is None or (not variant_id and chosen["variant"] is not None):
        # No option picked yet, or the one they picked has gone.
        gone = "Sorry, that option just sold out. " if variant_id else ""
        body = f"{gone}Which {name} would you like?"
        rows = [(f"uri:{action}:{item_id}:{w['variant']['_id']}", w["variant"]["name"], _money(to_minor(w["price"]), w["currency"]))
                for w in ways if w["variant"]]
        if not rows:
            chosen = ways[0]
        else:
            listed = "\n".join(f"• {t}, {d}" for _, t, d in rows[:10])
            tail = "\nThere are more options, just ask." if len(rows) > 10 else ""
            text, extras = f"{body}\n{listed}{tail}", {"choices": {"body": body + tail, "button": "Choose", "rows": rows[:10]}}
    if chosen is not None and ways:
        try:
            bag = await _put(db, conv, item, chosen["variant"], action == "add", tap)
        except OrderError as e:
            print(f"[Checkout] tap not added for {business_id}: {e.reason or e.detail}", flush=True)
            return None                                         # Jane or the team takes it from the words
        what = name + (f" ({chosen['variant']['name']})" if chosen["variant"] else "")
        count = sum(x["quantity"] for x in bag["lines"])
        # What the items come to. Delivery and the processing fee are added on the order page, never spelled out here.
        total = _money(bag["subtotal"] - bag["discount_total"], bag["currency"])
        text = f"{what} is in your bag. " + (f"You have {count} items, {total} so far." if count > 1 else f"That's {total}.")
        # The whole menu rides under the message, so they can add more, look in the bag, or check out — all by tapping.
        extras = {"replies": NAV}
        await db[ORDERS].update_one({"_id": bag["_id"]}, {"$set": {"awaiting_at": utcnow()}})      # they are being shown the total now
        await _lead(db, conv, item)
    return await _say(db, conv, text, f"tap:{tap}", extras, transport)


async def _nav(db, conv: dict, which: str, tap: str, transport) -> Optional[dict]:
    """A tap on the shopping menu: browse and add more, look in the bag, check out, or open the full shop page.
    Every step is a tap and every onward link is a button, so the customer never types or sees a raw link."""
    from app.agents.checkout import shop
    business_id, cid = conv["workspace_id"], str(conv["_id"])
    bag = await _bag(db, business_id, cid)
    if which == "shop":
        url = await shop.link_for(db, conv)
        text = f"Here's everything we have 👇\n{url}" if url else "Tell me what you're after and I'll find it for you."
        return await _say(db, conv, text, f"nav:{tap}", {"link_label": "See all items"}, transport)
    if which == "more":
        rows = []
        for it in await shop.listing(db, business_id):
            if it.get("sold_out"):
                continue
            price = _money(it["price"], it["currency"])
            rows.append((f"uri:add:{it['id']}", it["name"], f"from {price}" if it.get("from_price") else price))
            if len(rows) >= 9:                      # leave room for "See all items"; the full list lives on the shop page
                break
        if not rows:
            return await _say(db, conv, "What would you like? Tell me and I'll check for you.", f"nav:{tap}", {}, transport)
        rows.append((SHOP, "🔎 See all items", "Open the full shop page"))
        body = "What would you like to add?"
        return await _say(db, conv, body, f"nav:{tap}", {"choices": {"body": body, "button": "Browse", "rows": rows}}, transport)
    if which == "pay":
        if not bag or not bag.get("lines"):
            return await _say(db, conv, "Your bag is empty. Tap Add more to start. 🛍️", f"nav:{tap}", {"replies": _EMPTY}, transport)
        link = checkout_link(bag)
        text = f"Here's your order — tap to pay and finish 👇\n{link}" if link else "Reply yes and I'll confirm your order."
        return await _say(db, conv, text, f"nav:{tap}", {"link_label": "Check out"} if link else {}, transport)
    # which == "bag": show what's in it, with the total, and a way to keep shopping or check out.
    if not bag or not bag.get("lines"):
        return await _say(db, conv, "Your bag is empty right now. 🛍️ Tap Add more to start.", f"nav:{tap}", {"replies": _EMPTY}, transport)
    lines = []
    for x in bag["lines"]:
        snap = x.get("snapshot") or {}
        name = snap.get("name") or "Item"
        if snap.get("variant"):
            name += f" ({snap['variant']})"
        lines.append(f"• {name} ×{x['quantity']} — {_money(x.get('line_total') or 0, bag['currency'])}")
    total = _money(bag["subtotal"] - bag["discount_total"], bag["currency"])
    text = "🛒 Your bag\n" + "\n".join(lines) + f"\n\nItems total: {total}\nDelivery and any processing fee are added at checkout."
    return await _say(db, conv, text, f"nav:{tap}", {"replies": [(MORE, "➕ Add more"), (PAY, "✅ Check out")]}, transport)


async def _receipt(db, conv: dict, answer: str, order_id: str, tap: str) -> Optional[dict]:
    """ "I've received it" / "Not received yet" under the delivered message. Only for an order from this same chat."""
    from app.agents.orders import receipt
    db = primary(db)
    order = await db[ORDERS].find_one({"_id": order_id, "business_id": conv["workspace_id"], "source": "onebox",
                                       "source_ref": str(conv["_id"])})
    if not order:
        return None
    try:
        if answer == receipt.GOT:
            await receipt.confirm(db, order, receipt.BY_CUSTOMER, "customer")
        else:
            await receipt.dispute(db, order, "", "customer")
    except OrderError as e:
        print(f"[Checkout] receipt tap on {order['order_number']} not applied: {e.reason or e.detail}", flush=True)
        return None                                             # Jane reads the words
    return {"status": "button", "delivery": "handled"}           # the thank-you / sorry message goes out with the order event


async def _lead(db, conv: dict, item: dict) -> None:
    from app.agents.inbox import labels
    from app.agents.inbox.entities import CONVERSATIONS
    if not conv.get("lead_stage") and not labels.has(conv, labels.CLIENTS):
        await db[CONVERSATIONS].update_one({"_id": conv["_id"], "lead_stage": {"$in": [None, ""]}},
                                           {"$set": {"lead_stage": "new", "lead_interest": item["name"][:200]}})


async def _say(db, conv: dict, text: str, key: str, extras: dict, transport) -> dict:
    from app.agents.inbox.accounts import account_for
    from app.agents.inbox.labels import AGENT_ACTOR
    from app.agents.inbox.meta_transport import meta_transport
    from app.agents.inbox.send import send_reply
    record = await send_reply(db, conv["workspace_id"], str(conv["_id"]), text, idempotency_key=key, actor_id=AGENT_ACTOR,
                              transport=transport or meta_transport, account=await account_for(db, conv) or {}, order_update=True, extras=extras)
    return {"status": "button", "delivery": record.get("delivery")}

