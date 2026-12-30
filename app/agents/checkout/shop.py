"""The shop page: everything a business sells, for customers to look through and add to their order.

Each item shows its photo, description, options and price, and whether it can be bought right now; never how many are
left. A chat has its own private link (Jane shares it), and what is added there goes into that chat's bag, the same
order the chat buttons and Jane fill. From the order page, "Add more items" adds straight to that order."""
from __future__ import annotations

import secrets
from typing import Any, Optional

from app.agents.catalog.items import get_item
from app.agents.catalog.models import ITEMS, CatalogError, utcnow
from app.agents.inbox.entities import CONVERSATIONS
from app.agents.orders import service as orders
from app.agents.orders.models import CONFIRMED, EDITABLE, MAX_LINES, ORDERS, PAID, OrderError, to_minor

from . import service as checkout, switches
from .chat_buttons import _bag, options

FIELD = "shop_token"
MOST_ITEMS = 120
_indexed = False


class ShopError(OrderError):
    pass


async def _index(db) -> None:
    global _indexed
    if not _indexed:
        await db[CONVERSATIONS].create_index(FIELD, unique=True, sparse=True)
        _indexed = True


def _url(token: str) -> str:
    from .links import settings
    base = (settings.WEB_APP_URL or "").strip("'\" ").rstrip("/")
    return f"{base}/shop/?s={token}" if base and token else ""


async def link_for(db, conv: dict) -> str:
    """This chat's own link to the shop page, made the first time it is asked for. Empty without a web address."""
    if not _url("x"):
        return ""
    if conv.get(FIELD):
        return _url(conv[FIELD])
    await _index(db)
    token = secrets.token_urlsafe(18)
    await db[CONVERSATIONS].update_one({"_id": conv["_id"], FIELD: {"$exists": False}}, {"$set": {FIELD: token}})
    got = await db[CONVERSATIONS].find_one({"_id": conv["_id"]}, {FIELD: 1})
    return _url((got or {}).get(FIELD, ""))


async def has_items(db, business_id: str) -> bool:
    return bool(await db[ITEMS].find_one({"business_id": business_id, "status": "active"}, {"_id": 1}))


async def _conversation(db, token: str) -> dict:
    conv = await db[CONVERSATIONS].find_one({FIELD: token}) if token else None
    if not conv:
        raise ShopError("This shop link isn't working. Ask in the chat for a new one.", 404, "not_found")
    return conv


# ── what is for sale ─────────────────────────────────────────────────────────

def _image(item: dict) -> str:
    return next((u for u in item.get("images") or [] if str(u).startswith(("https://", "http://"))), "")


def _labels(item: dict, ways: list[dict]) -> list[str]:
    """The colour/design words for this item, for the picker's filter chips and scoped search: the
    vendor's photo labels, any colour attribute, and the option names. Deduped, lowercase."""
    out: list[str] = []
    for v in (item.get("image_labels") or {}).values():
        s = str(v or "").strip().lower()
        if s and s not in out:
            out.append(s)
    for k, v in (item.get("attributes") or {}).items():
        if str(k).strip().lower() in ("colour", "color"):
            s = str(v or "").strip().lower()
            if s and s not in out:
                out.append(s)
    for w in ways:
        s = str((w.get("variant") or {}).get("name") or "").strip().lower()
        if s and s not in out:
            out.append(s)
    return out[:12]


async def listing(db, business_id: str) -> list[dict]:
    """Every active item with a price, newest changes first, sold-out ones last. No stock counts."""
    from app.agents.catalog.items import effective_price, list_variants
    from app.agents.inbox.order_flow import bought_by_link
    rows = await db[ITEMS].find({"business_id": business_id, "status": "active"}).sort("updated_at", -1).limit(MOST_ITEMS).to_list(MOST_ITEMS)
    out = []
    for row in rows:
        if bought_by_link(row):
            continue
        item, ways = await options(db, business_id, row["_id"])
        if item is None:
            continue
        if not ways:
            variants = [v for v in await list_variants(db, business_id, row["_id"]) if v["status"] == "active"]
            prices = [p for p, _ in (effective_price(item, v) for v in variants or [None]) if p is not None]
            if not prices:
                continue                        # no price: the shop quotes it in the chat
            price, currency = min(prices), item.get("currency") or "NGN"
        else:
            price, currency = min(w["price"] for w in ways), ways[0]["currency"]
        out.append({
            "id": item["_id"], "name": item["name"], "description": (item.get("description") or "")[:600],
            "category": item.get("category") or "", "image": _image(item), "currency": currency,
            "price": to_minor(price),
            "from_price": len({w["price"] for w in ways}) > 1,
            "options": [{"id": w["variant"]["_id"], "name": w["variant"].get("name") or "", "price": to_minor(w["price"])}
                        for w in ways if w["variant"]],
            "labels": _labels(item, ways),
            "sold_out": not ways,
            "needs_time": item.get("availability_type") in checkout.TIMED,
        })
    return sorted(out, key=lambda i: i["sold_out"])


def _bag_line(line: dict, image: str = "") -> dict:
    """One line of the cart for the shop page: enough to list and change it, never how many are left."""
    snap = line.get("snapshot") or {}
    return {"id": line["id"], "item_id": line.get("catalog_item_id", ""), "variant_id": line.get("variant_id"),
            "name": snap.get("name", ""), "variant": snap.get("variant", ""), "quantity": line["quantity"],
            "unit_amount": line.get("unit_amount") or 0, "line_total": line.get("line_total") or 0,
            "currency": line.get("currency") or "NGN", "image": image}


async def _line_images(db, business_id: str, lines: list) -> dict:
    """The product picture for each cart line, so the cart shows the same image as the shop grid.
    One lookup per distinct item; a line whose item is gone just has no picture."""
    out: dict[str, str] = {}
    for item_id in {line.get("catalog_item_id") for line in lines if line.get("catalog_item_id")}:
        try:
            out[item_id] = _image(await get_item(db, business_id, item_id))
        except CatalogError:
            out[item_id] = ""
    return out


async def _bag_summary(db, bag: Optional[dict]) -> dict:
    if not bag:
        return {"count": 0, "items_total": 0, "currency": "NGN", "token": "", "lines": []}
    images = await _line_images(db, bag["business_id"], bag["lines"])
    return {"count": sum(line["quantity"] for line in bag["lines"]), "items_total": bag["subtotal"] - bag["discount_total"],
            "currency": bag["currency"], "token": bag["public_token"],
            "lines": [_bag_line(line, images.get(line.get("catalog_item_id", ""), "")) for line in bag["lines"]]}


async def _stopped(db, business_id: str, channel: str) -> str:
    return await switches.stopped_for(db, business_id, channel)


# ── adding ───────────────────────────────────────────────────────────────────

def _quantity(raw: Any) -> int:
    if not isinstance(raw, int) or isinstance(raw, bool) or not 1 <= raw <= checkout.MAX_PER_LINE:
        raise ShopError(f"Choose between 1 and {checkout.MAX_PER_LINE}.", 400, "bad_quantity")
    return raw


async def _chosen(db, business_id: str, item_id: Any, variant_id: Any) -> dict:
    item, ways = await options(db, business_id, str(item_id or ""))
    if not item:
        raise ShopError("That item isn't for sale any more.", 404, "gone")
    if not ways:
        raise ShopError(f"Sorry, {item['name']} just sold out.", 409, "sold_out")
    variant_id = str(variant_id or "")
    if any(w["variant"] for w in ways) and not variant_id:
        raise ShopError("Choose an option first.", 400, "pick_option")
    if not any((w["variant"] or {}).get("_id", "") == variant_id for w in ways):
        raise ShopError("That option just sold out. Choose another one.", 409, "sold_out")
    return {"catalog_item_id": item["_id"], "variant_id": variant_id or None}


async def _into(db, bag: dict, raw: dict, quantity: int, key: str) -> dict:
    """Adds to an order that can still change. key: the same tap sent twice adds once."""
    for _ in range(4):
        if key and key in (bag.get("taps") or []):
            return bag
        new = await orders._snapshot_line(db, bag["business_id"], {**raw, "quantity": quantity}, utcnow())
        if new["currency"] != bag["currency"]:
            raise ShopError("One order can't mix currencies.", 409, "mixed_currency")
        lines = [dict(x) for x in bag["lines"]]
        same = next((x for x in lines if x["catalog_item_id"] == new["catalog_item_id"] and x.get("variant_id") == new["variant_id"]), None)
        if same is None:
            if len(lines) >= MAX_LINES:
                raise ShopError("Your order is full. Check out these items first.", 409, "full")
            lines.append(new)
        else:
            same["quantity"] = min(checkout.MAX_PER_LINE, same["quantity"] + quantity)
            same["line_total"] = (same["unit_amount"] or 0) * same["quantity"]
        try:
            saved = await checkout._save(db, bag, {"lines": lines, **({"taps": [*(bag.get("taps") or []), key][-30:]} if key else {}),
                                                   **checkout._totals(bag, lines, bag["fees_total"])}, EDITABLE)
        except OrderError:
            fresh = await db[ORDERS].find_one({"_id": bag["_id"]})
            if not fresh or fresh["status"] not in EDITABLE:
                raise ShopError("This order is already placed. Start a new one in the chat.", 409, "placed")
            bag = fresh
            continue
        await orders._log(db, saved, "updated", checkout.ACTOR, {"fields": ["lines"], "from": "shop"})
        return saved
    raise ShopError("Your order just changed. Try again.", 409, "changed")


# ── from the chat's own link ─────────────────────────────────────────────────

async def _current(db, business_id: str, cid: str) -> Optional[dict]:
    """The order this chat is building — editable, or placed but not yet paid — so the shop keeps showing the same
    cart after the customer has reached the pay page, instead of starting them over."""
    editable = await _bag(db, business_id, cid)
    if editable:
        return editable
    return await db[ORDERS].find_one(
        {"business_id": business_id, "source": "onebox", "source_ref": cid, "status": CONFIRMED,
         "payment_status": {"$ne": PAID}, "paid_amount": 0, "payment_claimed_at": {"$exists": False}},
        sort=[("created_at", -1)])


async def _for_editing(db, business_id: str, cid: str) -> Optional[dict]:
    """The chat's order, ready to change: a placed-but-unpaid one is reopened first so adding keeps the same cart."""
    order = await _current(db, business_id, cid)
    if order and order["status"] not in EDITABLE:
        order = await orders.reopen(db, business_id, order["_id"], checkout.ACTOR)
    return order


async def view(db, token: str) -> dict:
    conv = await _conversation(db, token)
    business_id = conv["workspace_id"]
    return {"shop": await checkout._shop(db, business_id), "items": await listing(db, business_id),
            "bag": await _bag_summary(db, await _current(db, business_id, str(conv["_id"]))),
            "stopped": await _stopped(db, business_id, conv.get("platform", ""))}


async def add(db, token: str, body: Any) -> dict:
    body = body if isinstance(body, dict) else {}
    conv = await _conversation(db, token)
    business_id, cid = conv["workspace_id"], str(conv["_id"])
    if await _stopped(db, business_id, conv.get("platform", "")):
        raise ShopError("The shop isn't taking orders here right now.", 409, "stopped")
    quantity = _quantity(body.get("quantity", 1))
    raw = await _chosen(db, business_id, body.get("item_id"), body.get("variant_id"))
    key = str(body.get("key") or "")[:64]
    bag = await _for_editing(db, business_id, cid)
    if not bag:
        made = await orders.create_order(db, business_id, {
            "source": "onebox", "source_ref": cid, "items": [{**raw, "quantity": quantity}],
            "customer": {"name": conv.get("display_name", ""), "channel": conv.get("platform", "")}},
            checkout.ACTOR, idempotency_key=f"shop:{key}" if key else "")
        bag = await orders.send_quote(db, business_id, made["_id"], checkout.ACTOR)
        if key:
            await db[ORDERS].update_one({"_id": bag["_id"]}, {"$addToSet": {"taps": key}})
    else:
        bag = await _into(db, bag, raw, quantity, key)
    return {"bag": await _bag_summary(db, await db[ORDERS].find_one({"_id": bag["_id"]}))}


async def change(db, token: str, body: Any) -> dict:
    """Change quantities in this chat's cart. body: {"lines": [{"id", "quantity"}]}; quantity 0 takes a line out."""
    body = body if isinstance(body, dict) else {}
    conv = await _conversation(db, token)
    business_id, cid = conv["workspace_id"], str(conv["_id"])
    bag = await _for_editing(db, business_id, cid)
    if not bag:
        return {"bag": await _bag_summary(db, None)}
    changes = body.get("lines")
    if not isinstance(changes, list) or not changes:
        raise ShopError("Nothing to change.", 400, "no_changes")
    await checkout.change_lines(db, bag["public_token"], changes)
    return {"bag": await _bag_summary(db, await _bag(db, business_id, cid))}


async def clear(db, token: str) -> dict:
    """Empty this chat's cart in one go."""
    conv = await _conversation(db, token)
    business_id, cid = conv["workspace_id"], str(conv["_id"])
    bag = await _for_editing(db, business_id, cid)
    if bag and bag.get("lines"):
        await checkout.change_lines(db, bag["public_token"], [{"id": line["id"], "quantity": 0} for line in bag["lines"]])
    return {"bag": await _bag_summary(db, None)}


# ── from the order page ──────────────────────────────────────────────────────

async def _editable(db, token: str) -> dict:
    order = await orders.get_by_token(db, token)
    if order["status"] not in EDITABLE:
        raise ShopError("This order is already placed, so items can't be added here. Ask in the chat.", 409, "placed")
    return order


async def for_order(db, token: str) -> dict:
    order = await _editable(db, token)
    return {"shop": await checkout._shop(db, order["business_id"]), "items": await listing(db, order["business_id"]),
            "bag": await _bag_summary(db, order), "stopped": ""}


async def add_to_order(db, token: str, body: Any) -> dict:
    body = body if isinstance(body, dict) else {}
    order = await _editable(db, token)
    raw = await _chosen(db, order["business_id"], body.get("item_id"), body.get("variant_id"))
    saved = await _into(db, order, raw, _quantity(body.get("quantity", 1)), str(body.get("key") or "")[:64])
    return {"bag": await _bag_summary(db, saved)}


async def change_in_order(db, token: str, body: Any) -> dict:
    """Change quantities while adding more to this order. body: {"lines": [{"id", "quantity"}]}; 0 removes a line."""
    order = await _editable(db, token)
    changes = body.get("lines") if isinstance(body, dict) else None
    if not isinstance(changes, list) or not changes:
        raise ShopError("Nothing to change.", 400, "no_changes")
    await checkout.change_lines(db, order["public_token"], changes)
    # Emptying the last line cancels the order; show a clean, empty cart then, like the shop link does.
    fresh = await orders.get_by_token(db, token)
    return {"bag": await _bag_summary(db, fresh if fresh["status"] in EDITABLE else None)}


async def clear_in_order(db, token: str) -> dict:
    """Empty what's being added back to this order, in one go."""
    order = await _editable(db, token)
    if order.get("lines"):
        await checkout.change_lines(db, order["public_token"], [{"id": line["id"], "quantity": 0} for line in order["lines"]])
    return {"bag": await _bag_summary(db, None)}
