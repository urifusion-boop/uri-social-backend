"""Checkout: the page a customer opens from the chat to finish an order. No account and no password; the
order's private link is the only way in.

The page shows and changes an order that already exists, so prices, stock holds, payments and expiry all
stay in app.agents.orders. Nothing the browser sends is trusted: it can choose quantities, times and
where to deliver, never a price."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import secrets
from datetime import datetime
from typing import Any, Optional

from bson import ObjectId
from pymongo import ReturnDocument

from app.agents.catalog import availability
from app.agents.catalog.items import effective_price, get_item, get_variant
from app.agents.catalog.models import AWAITING, RESERVATIONS, CatalogError, iso, utcnow
from app.agents.inbox import business
from app.agents.checkout import codes, pickup, switches
from app.agents.checkout.payments import flow
from app.agents.delivery import pricing
from app.agents.delivery.models import DeliveryError
from app.agents.orders import receipt, progress, returns, service as orders, update_route
from app.agents.orders.models import (
    CANCELLED, COMPLETED, CONFIRMED, DELIVERY_FAILED, EDITABLE, EXPIRED, FULFILLED, NOT_STARTED, ON_THE_WAY, OPEN, ORDERS, PAID, PAYMENTS, PENDING, QUEUED, REFUNDS, RETURNED,
    OrderError, to_minor,
)

ACTOR = "customer:checkout"
MAX_PER_LINE = 50
TIMED = ("capacity", "schedule")
NEEDS_ADDRESS = ("physical", "made_to_order")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")


class CheckoutError(OrderError):
    """fields: {name: what to fix}, shown beside each box."""

    def __init__(self, detail: str, status: int = 400, reason: str = "", fields: Optional[dict] = None):
        super().__init__(detail, status, reason)
        self.fields = fields or {}


# ── who is looking ───────────────────────────────────────────────────────────

def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def knows_customer(order: dict, key: str) -> bool:
    """The browser that typed the address sees it again. Anyone else the link was forwarded to doesn't."""
    saved = order.get("checkout_key") or ""
    return bool(saved and key) and hmac.compare_digest(saved, _hash(key))


def _hide(value: str, keep: int = 4) -> str:
    return f"•••• {value[-keep:]}" if len(value) > keep else ("••••" if value else "")


# ── what the page shows ──────────────────────────────────────────────────────

_HEX = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def _brand_color(colors: Any) -> str:
    """The shop's own colour for the public pages: the first brand colour dark enough to carry white
    text, so a vendor's deep brand colour themes the page while a pale one leaves the default in place."""
    for raw in colors or []:
        c = str(raw or "").strip()
        if not _HEX.match(c):
            continue
        h = c[1:]
        if len(h) == 3:
            h = "".join(ch * 2 for ch in h)
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
        if (0.299 * r + 0.587 * g + 0.114 * b) / 255 <= 0.62:   # dark enough for white-on-colour
            return f"#{h.lower()}"
    return ""


async def _shop(db, workspace_id: str) -> dict:
    from app.agents.inbox.agent import _brand_profile
    profile = await _brand_profile(db, workspace_id) or {}
    logo = str(profile.get("logo_url") or "")
    return {"name": str(profile.get("brand_name") or "").strip() or "The shop",
            "logo": logo if logo.startswith(("https://", "http://")) else "",
            "color": _brand_color(profile.get("brand_colors"))}


async def _line(db, order: dict, line: dict, now: datetime) -> dict:
    """One line as it stands this minute. `problem` is why it can't be bought yet, empty when it can."""
    out: dict[str, Any] = {
        "id": line["id"], "name": line["snapshot"]["name"], "variant": line["snapshot"].get("variant", ""), "quantity": line["quantity"],
        "unit_amount": line["unit_amount"], "line_total": line["line_total"], "image": "", "item_type": line.get("item_type", ""),
        "start_at": iso(line["start_at"]) if isinstance(line.get("start_at"), datetime) else line.get("start_at"),
        "fulfilment_status": line["fulfilment_status"], "max_quantity": MAX_PER_LINE, "problem": "", "was_amount": None}
    try:
        item = await get_item(db, order["business_id"], line["catalog_item_id"])
    except CatalogError:
        return {**out, "problem": "gone"} if order["status"] in EDITABLE else out
    out["image"] = next((u for u in item.get("images") or [] if u.startswith(("https://", "http://"))), "")
    out["timezone"] = (item.get("availability_config") or {}).get("timezone") or "Africa/Lagos"
    if order["status"] not in EDITABLE:
        return out
    if line["needs_quote"]:
        return {**out, "problem": "needs_quote"}
    try:
        variant = await get_variant(db, order["business_id"], item["_id"], line["variant_id"]) if line.get("variant_id") else None
        have = await availability.check(db, order["business_id"], item["_id"], line.get("variant_id"), line["quantity"], line.get("start_at"), now=now)
    except CatalogError:
        return {**out, "problem": "gone"}
    price = to_minor(effective_price(item, variant)[0])
    if price is not None and price != line["unit_amount"]:
        out.update(was_amount=line["unit_amount"], unit_amount=price, line_total=price * line["quantity"])
    left = have.get("available_quantity")
    if left is not None:
        out["max_quantity"] = max(0, min(MAX_PER_LINE, left))
    if item["availability_type"] in TIMED:
        out["needs_time"] = True
        if not line.get("start_at"):
            out["slots"] = [{"start_at": s["start_at"], "remaining": s["remaining"]} for s in have.get("slots", [])]
            return {**out, "max_quantity": MAX_PER_LINE, "problem": "pick_time" if out["slots"] else "no_times"}
        if not have["available"]:
            other = await availability.check(db, order["business_id"], item["_id"], line.get("variant_id"), line["quantity"], now=now)
            out["slots"] = [{"start_at": s["start_at"], "remaining": s["remaining"]} for s in other.get("slots", [])]
            return {**out, "max_quantity": MAX_PER_LINE, "problem": "pick_time" if out["slots"] else "no_times"}
    if not have["available"]:
        out["problem"] = ("not_enough" if left else "gone" if have.get("reason") in ("not_for_sale", "unknown_variant") else "sold_out")
    return out


def _needs_address(order: dict) -> bool:
    return any(line.get("item_type") in NEEDS_ADDRESS for line in order["lines"])


def _delivery_fee(order: dict) -> int:
    """What the shop charges to deliver this order, remembered while the customer looks at pickup."""
    return order.get("delivery_fee", order["fees_total"])


def _delivery_options(order: dict, details: dict, distance: Optional[dict] = None) -> list[dict]:
    """With distance (the shop delivers through Chowdeck) delivery has no set fee: it is priced for the customer's own
    address, and the fee shown is the price for the address already on the order, or 0 until there is one."""
    if not _needs_address(order):
        return []
    info = details.get("delivery") or {}
    if distance:
        q = pricing.kept(order, (order.get("delivery") or {}).get("address", ""), distance["pickup_address"])
        options = [{"method": "delivery", "fee": q["price"] if q else 0, "by_distance": True,
                    "from": pricing.area(distance["pickup_address"]), "areas": info.get("areas", ""), "fees": "",
                    "time": info.get("time", "")}]
    else:
        options = [{"method": "delivery", "fee": _delivery_fee(order), "areas": info.get("areas", ""), "fees": info.get("fees", ""),
                    "time": info.get("time", "")}]
    return options


async def _ways(db, order: dict, details: dict) -> list[dict]:
    """The shop's own ways: its delivery price, and pickup. A rider the shop books later is paid from its delivery balance.
    Pickup comes with the times customers can choose, while they can still choose one."""
    distance = await pricing.by_distance(db, order["business_id"])
    options = _delivery_options(order, details, distance)
    if not _needs_address(order):
        return options
    # Pickup is ALWAYS offered: a customer can always choose to collect from the vendor instead of paying for
    # delivery. Even a shop that only delivers has a pickup point — it's where the rider would collect from — so
    # "come and get it yourself" is always a choice. Where to come: the address the shop typed, else the point its
    # deliveries leave from (its Chowdeck pickup point), else a plain "At the shop". Times show when the shop set hours.
    info = details.get("delivery") or {}
    hours = await pickup.read(db, order["business_id"])
    typed = (info.get("pickup") or "").strip()
    where = typed or ((distance or {}).get("pickup_address") or "").strip() or "At the shop"
    pick = {"method": "pickup", "fee": 0, "where": where}
    if _details_open(order):
        pick["times"] = pickup.slots(hours)
    options.append(pick)
    return options


async def _awaiting_shop(db, order: dict) -> bool:
    """Something here is only sold once the shop has said yes, so nobody is asked to pay yet."""
    ids = [line["reservation_id"] for line in order["lines"] if line.get("reservation_id")]
    return bool(ids) and bool(await db[RESERVATIONS].find_one({"_id": {"$in": ids}, "status": AWAITING}))


async def _pay(db, order: dict, details: dict) -> Optional[dict]:
    """How this order is paid. Only through Squad: customers are never given a shop's own account, and nothing is paid
    on delivery. `methods`, `note` and `on_delivery` stay in the reply, always empty, for pages still open from before.
    Orders that chose pay on delivery or said "I've paid" before that keep their state until they're settled."""
    if order["status"] not in OPEN or order["due_amount"] <= 0 or order["payment_status"] == PAID:
        return None
    if await _awaiting_shop(db, order):
        return {"state": "shop_first", "methods": [], "note": "", "reference": ""}
    if order.get("test"):
        return {"state": "test", "methods": [], "note": "", "reference": "", "online": None, "on_delivery": ""}
    online = await flow.offered(db, order)
    later = progress.way(order) if order.get("pay_on_delivery") else ""
    state = ("on_delivery" if order.get("pay_on_delivery") else "claimed" if order.get("payment_claimed_at")
             else "ready" if online else "unavailable")
    return {"state": state, "online": online, "on_delivery": later, "methods": [], "note": "", "reference": ""}


async def _newer(db, order: dict) -> str:
    """When Jane replaced this order, the link in the older message leads to the one that counts."""
    if order["status"] not in (CANCELLED, EXPIRED) or order["source"] != "onebox" or not order.get("source_ref"):
        return ""
    row = await db[ORDERS].find_one({"business_id": order["business_id"], "source": "onebox", "source_ref": order["source_ref"],
                                     "created_at": {"$gt": order["created_at"]}, "status": {"$nin": [CANCELLED, EXPIRED]}},
                                    sort=[("created_at", -1)])
    return (row or {}).get("public_token", "")


RETURN_REASONS = {"damaged": "It arrived damaged", "wrong": "It's the wrong item", "different": "It's not as described",
                  "size": "Wrong size or fit", "unwanted": "I changed my mind", "other": "Something else"}


def _can_return(line: dict, asked: list[dict]) -> int:
    """How many of this line the customer may still ask to return. Once the shop has said no, the chat is the place to ask."""
    if line.get("item_type") not in NEEDS_ADDRESS or line["fulfilment_status"] not in (FULFILLED, RETURNED):
        return 0
    return max(0, line["quantity"] - sum(r["quantity"] for r in asked if r["line_id"] == line["id"]))


async def _rider_booked_at(db, order: dict) -> Optional[datetime]:
    """When the rider now on this order was booked; None with no rider, or one that was cancelled or failed."""
    from app.agents.delivery.models import CANCELLED as RIDER_CANCELLED, FAILED as RIDER_FAILED, JOBS
    job_id = (order.get("delivery") or {}).get("job_id")
    job = job_id and await db[JOBS].find_one({"_id": job_id}, {"status": 1, "booked_at": 1})
    if not job or job.get("status") in (RIDER_CANCELLED, RIDER_FAILED):
        return None
    return job.get("booked_at")


async def _after_sale(db, order: dict, mine: bool) -> dict:
    """Where it has got to, and anything on its way back."""
    paid = await db[PAYMENTS].find_one({"order_id": order["_id"], "status": PAID}, sort=[("created_at", -1)])
    asked = await returns.list_returns(db, order["business_id"], order["_id"])
    refunds = await db[REFUNDS].find({"order_id": order["_id"], "status": "requested"}).to_list(50)
    live = order["status"] in (*OPEN, COMPLETED)
    return {
        "progress": [{**s, "at": iso(s["at"]) if s["at"] else None} for s in progress.steps(
            order, (paid or {}).get("paid_at") or (paid or {}).get("created_at"), await _rider_booked_at(db, order))],
        "delivery_note": order.get("delivery_note", "") if order["status"] in OPEN and progress.stage(order) != FULFILLED else "",
        "delivery_failed": order["status"] in OPEN and progress.stage(order) == DELIVERY_FAILED,
        "returnable": {line["id"]: n for line in order["lines"] if live and (n := _can_return(line, asked))},
        "return_reasons": [{"key": k, "label": v} for k, v in RETURN_REASONS.items()],
        "my_returns": [{"id": r["_id"], "item": returns.item_name(order, r), "reason": r.get("reason", ""), "status": r["status"],
                        "note": r.get("decision_note", ""), "at": iso(r["created_at"]), "wants": r.get("wants", ""),
                        "photos": r.get("photos", []) if mine else []} for r in asked],
        "refund_pending": sum(r["amount"] for r in refunds),
    }


async def opened(db, order: dict) -> None:
    """The first time the order page was opened, for Insights. Written once."""
    if not order.get("opened_at"):
        await db[ORDERS].update_one({"_id": order["_id"], "opened_at": None}, {"$set": {"opened_at": utcnow()}})


async def view(db, order: dict, key: str = "") -> dict:
    now, details = utcnow(), await business.for_customers(db, order["business_id"])
    lines = [await _line(db, order, line, now) for line in order["lines"]]
    editable = order["status"] in EDITABLE
    sums = ("subtotal", "discount_total", "fees_total", "tax_total", "total")
    fresh = _totals(order, lines, order["fees_total"]) if editable and not any(line["unit_amount"] is None for line in lines) else order
    money, code = {**{k: fresh[k] for k in sums}, "payment_fee": fresh.get("payment_fee", 0)}, fresh.get("code")
    mine, customer, place = knows_customer(order, key), order["customer"], order["delivery"]
    show = (lambda v: v) if mine else _hide
    has_details = bool(order.get("details_at"))
    stopped = await switches.stopped_for(db, order["business_id"], order["customer"].get("channel", "")) if editable and not order.get("test") else ""
    return {
        "shop": await _shop(db, order["business_id"]), "channel": customer.get("channel", ""), "order_number": order["order_number"],
        "test": bool(order.get("test")),
        "status": order["status"], "payment_status": order["payment_status"], "fulfilment_status": order["fulfilment_status"],
        "currency": order["currency"], **money, "paid_amount": order["paid_amount"],
        "due_amount": max(0, money["total"] - order["paid_amount"]), "refunded_amount": order.get("refunded_amount", 0),
        "lines": lines, "editable": editable, "stopped": stopped,
        "can_place": editable and not any(line["problem"] for line in lines),
        "details_editable": _details_open(order), "has_details": has_details, "mine": mine,
        "customer": {"name": customer.get("name", "") if mine or not has_details else customer.get("name", "").split(" ")[0],
                     "phone": show(customer.get("phone", "")), "email": customer.get("email", "") if mine else ("••••" if customer.get("email") else "")},
        "delivery": {"method": place.get("method", ""), "address": place.get("address", "") if mine else ("••••" if place.get("address") else ""),
                     "landmark": place.get("instructions", "") if mine else "",
                     "pickup_at": iso(place["pickup_at"]) if isinstance(place.get("pickup_at"), datetime) else None,
                     "pickup_label": pickup.label(place["pickup_at"]) if isinstance(place.get("pickup_at"), datetime) else ""},
        "delivery_options": await _ways(db, order, details), "rider": _tracking(order, mine), "needs_address": _needs_address(order),
        "updates": await _updates(db, order, customer),
        "returns": (details.get("returns") or {}).get("policy", ""), "pay": await _pay(db, order, details),
        "payment_due_at": iso(order["payment_due_at"]) if order.get("payment_due_at") else None, "newer": await _newer(db, order),
        **await _after_sale(db, order, mine),
        "code": {"code": code["code"], "amount": code["amount"], "min_total": code["min_total"]} if code else None,
        "cancel": _cancel_way(order), "cancel_request": _asked_to_cancel(order),
        "receipt": receipt.view(order),
    }


# ── changing the bag ─────────────────────────────────────────────────────────

async def _save(db, order: dict, changes: dict, allowed: tuple) -> dict:
    """Only if nobody (Jane, the team, another tab) changed the order since it was read."""
    won = await db[ORDERS].find_one_and_update(
        {"_id": order["_id"], "status": {"$in": list(allowed)}, "updated_at": order["updated_at"]},
        {"$set": {**changes, "updated_at": utcnow()}}, return_document=ReturnDocument.AFTER)
    if not won:
        raise CheckoutError("Your order just changed. Here is the latest.", 409, "changed")
    return won


def _totals(order: dict, lines: list[dict], fees: int, code: Any = "same") -> dict:
    """The shop's own discount stays as it was; the code's part is worked out again for these lines."""
    had = order.get("code") or None
    code = had if code == "same" else code
    items = sum(line["line_total"] for line in lines)
    by_shop = min(items, max(0, order["discount_total"] - (had or {}).get("amount", 0)))
    off = codes.worth(code, items - by_shop)
    money = orders.compute_totals(lines, fees, by_shop + off, order["tax_total"], order.get("fee_rule"))
    return {**money, "due_amount": max(0, money["total"] - order["paid_amount"]),
            **({"code": {**code, "amount": off} if code else None} if had or code else {})}


# ── a discount code ──────────────────────────────────────────────────────────

async def use_code(db, token: str, typed: Any) -> dict:
    """An empty code takes the one on the order off."""
    order = await orders.get_by_token(db, token)
    if order["status"] not in EDITABLE:
        raise CheckoutError("This order is already placed, so a code can't be added.", 409, "placed")
    if not codes.tidy(typed):
        return await _save(db, order, _totals(order, order["lines"], order["fees_total"], None), EDITABLE) if order.get("code") else order
    if order.get("code_tries", 0) >= codes.MOST_TRIES:
        raise CheckoutError("Too many tries. Ask for the code in the chat.", 429, "code", {"code": "Too many tries. Ask for the code in the chat."})
    try:
        row = await codes.usable(db, order, str(typed))
    except OrderError as e:
        await db[ORDERS].update_one({"_id": order["_id"]}, {"$inc": {"code_tries": 1}})
        raise CheckoutError(e.detail, 422, "code", {"code": e.detail})
    saved = await _save(db, order, _totals(order, order["lines"], order["fees_total"], codes.held(row)), EDITABLE)
    await orders._log(db, saved, "updated", ACTOR, {"fields": ["code"]})
    return saved


async def code_still_good(db, order: dict) -> dict:
    """The order as it can be placed now. A code that ended since is taken off, and the customer sees the new total first."""
    if not order.get("code"):
        return order
    try:
        await codes.usable(db, order, order["code"]["code"])
    except OrderError as e:
        await _save(db, order, _totals(order, order["lines"], order["fees_total"], None), EDITABLE)
        raise CheckoutError(f"{e.detail} It was taken off, so check the new total.", 409, "price_changed")
    digits = re.sub(r"\D", "", order["customer"].get("phone", ""))[-10:]
    money = _totals(order, order["lines"], order["fees_total"])
    money["code"] = {**money["code"], "phone": digits}
    return await _save(db, order, money, EDITABLE)


async def change_lines(db, token: str, changes: Any) -> dict:
    """[{id, quantity}] or [{id, start_at}]. Quantity 0 takes the line out."""
    order = await orders.get_by_token(db, token)
    if order["status"] not in EDITABLE:
        raise CheckoutError("This order is already placed, so the items can't be changed here. Ask in the chat.", 409, "placed")
    wanted = {str(c.get("id")): c for c in changes or [] if isinstance(c, dict)} if isinstance(changes, list) else {}
    if not wanted or not set(wanted) <= {line["id"] for line in order["lines"]}:
        raise CheckoutError("That item isn't in your bag.", 404, "unknown_line")
    lines = []
    for line in order["lines"]:
        change = wanted.get(line["id"], {})
        if "quantity" in change:
            qty = change["quantity"]
            if not isinstance(qty, int) or isinstance(qty, bool) or not 0 <= qty <= MAX_PER_LINE:
                raise CheckoutError(f"Choose between 0 and {MAX_PER_LINE}.")
            if qty == 0:
                continue
            line = {**line, "quantity": qty, "line_total": (line["unit_amount"] or 0) * qty}
        if change.get("start_at"):
            slot = await availability.check(db, order["business_id"], line["catalog_item_id"], line.get("variant_id"), line["quantity"],
                                            change["start_at"])
            if not slot["available"]:
                raise CheckoutError("That time was just taken. Pick another one.", 409, "slot_taken")
            line = {**line, "start_at": slot.get("start_at") or change["start_at"], "end_at": slot.get("end_at")}
        lines.append(line)
    if not lines:
        return await orders.cancel(db, order["business_id"], order["_id"], "Customer emptied the bag", ACTOR, "customer")
    saved = await _save(db, order, {"lines": lines, **_totals(order, lines, order["fees_total"])}, EDITABLE)
    await orders._log(db, saved, "updated", ACTOR, {"fields": ["lines"]})
    return saved


# ── who it is for and where it goes ──────────────────────────────────────────

def _details_open(order: dict) -> bool:
    """Until the shop starts on it, a customer who confirmed in the chat can still say where to deliver."""
    return order["status"] in EDITABLE or (order["status"] == CONFIRMED and order["fulfilment_status"] in (NOT_STARTED, QUEUED)
                                           and not order.get("details_at"))


def _checked(order: dict, raw: Any, options: list[dict]) -> tuple[dict, dict]:
    raw = raw if isinstance(raw, dict) else {}
    get = lambda k, n: re.sub(r"\s+", " ", str(raw.get(k) or "")).strip()[:n]
    name, phone, email, address, landmark = get("name", 120), get("phone", 30), get("email", 120), get("address", 300), get("landmark", 300)
    bad: dict[str, str] = {}
    if len(name) < 2:
        bad["name"] = "Enter your name"
    if not 7 <= len(re.sub(r"\D", "", phone)) <= 15 or re.search(r"[^\d+()\-. ]", phone):
        bad["phone"] = "Enter a full phone number"
    if email and not _EMAIL.match(email):
        bad["email"] = "Check this email address"
    method = ""
    if options:
        method = get("method", 20)
        if method not in {o["method"] for o in options}:
            bad["method"] = "Choose how to get it"
        elif method != "pickup" and len(address) < 6:
            bad["address"] = "Enter the full address"
    if bad:
        raise CheckoutError("Check the boxes marked below.", 422, "details", bad)
    where = {"method": method, "recipient": name, "phone": phone, **({"address": address, "instructions": landmark} if method not in ("", "pickup") else {})}
    return {**order["customer"], "name": name, "phone": phone, "email": email}, {k: v for k, v in where.items() if v}


async def save_details(db, token: str, raw: Any, key: str = "") -> tuple[dict, str]:
    """Returns the order and the key that lets this browser see the details again."""
    order = await orders.get_by_token(db, token)
    if not _details_open(order):
        raise CheckoutError("This order is already placed. Ask in the chat to change the address.", 409, "placed")
    options = await _ways(db, order, await business.for_customers(db, order["business_id"]))
    customer, delivery = _checked(order, raw, options)
    via, bad = update_route.check((raw or {}).get("updates") if isinstance(raw, dict) else None, await update_route.choices(db, order), customer["email"])
    if bad:
        raise CheckoutError("Check the boxes marked below.", 422, "details", bad)
    if via:
        customer["updates_via"] = via
    hours = await pickup.read(db, order["business_id"])
    if delivery.get("method") == "pickup" and hours["days"]:
        at = pickup.chosen(hours, (raw or {}).get("pickup_at") if isinstance(raw, dict) else None)
        if not at:
            raise CheckoutError("Choose when you'll come.", 422, "details", {"pickup_at": "Choose when you'll come"})
        delivery["pickup_at"] = at
    key = key if knows_customer(order, key) else secrets.token_urlsafe(24)
    changes: dict[str, Any] = {"customer": customer, "delivery": delivery, "details_at": utcnow(), "checkout_key": _hash(key)}
    distance = await pricing.by_distance(db, order["business_id"]) if options else None
    # A chat order the customer already said yes to gets its delivery price too, while nothing has been paid on it.
    priced = order["status"] in EDITABLE or (distance and order["status"] == CONFIRMED and not order["paid_amount"])
    if priced and options:
        if distance and delivery["method"] == "delivery":
            try:
                q = await pricing.price(db, order, delivery["address"], distance)
            except DeliveryError as e:
                raise CheckoutError(e.detail, 422, "details", {"address": e.detail}) from e
            own, changes[pricing.FIELD] = q["price"], q
            # Uri books and pays this rider, so the delivery fee routes to Uri in the payment split.
            delivery["by_distance"] = True
        else:
            delivery.pop("by_distance", None)
            own = _delivery_fee(order) if not distance else (order.get("delivery_fee") or 0)
        fee = own if delivery["method"] == "delivery" else 0
        changes.update(delivery_fee=own, **_totals(order, order["lines"], fee))
    saved = await _save(db, order, changes, (*EDITABLE, CONFIRMED))
    await orders._log(db, saved, "updated", ACTOR, {"fields": ["customer", "delivery"]})
    return saved, key


async def delivery_price(db, token: str, address: Any) -> dict:
    """The price to deliver this order to an address the customer is typing, before they save their details: from where
    to where, and how much. Only for a shop that delivers through Chowdeck."""
    order = await orders.get_by_token(db, token)
    if not _details_open(order):
        raise CheckoutError("This order is already placed. Ask in the chat to change the address.", 409, "placed")
    distance = await pricing.by_distance(db, order["business_id"]) if _needs_address(order) else None
    if not distance:
        raise CheckoutError("This shop sets its own delivery fee.", 409, "not_by_distance")
    try:
        return pricing.shown(await pricing.price(db, order, str(address or ""), distance))
    except DeliveryError as e:
        raise CheckoutError(e.detail, e.status if e.status in (400, 422, 429, 503) else 422, e.reason or "unpriced",
                            {"address": e.detail}) from e


async def _updates(db, order: dict, customer: dict) -> Optional[dict]:
    """Where later updates go, for buyers on Instagram and Messenger. None when the chat itself carries them."""
    offered = await update_route.choices(db, order)
    return {**offered, "chosen": customer.get("updates_via") or offered["default"]} if offered else None


RIDER_STEPS = {"booking": "booked", "preparing": "booked", "awaiting_pickup": "at_pickup", "in_transit": "on_the_way"}


def _tracking(order: dict, mine: bool) -> Optional[dict]:
    """The rider the shop booked: where to follow it, the code to give the rider, and who the rider is once Chowdeck has
    assigned one. The code and the rider's phone only for the customer's own browser."""
    d = order.get("delivery") or {}
    if order["status"] not in OPEN or not d.get("tracking_url") or progress.stage(order) == FULFILLED:
        return None                         # delivered: no rider to follow any more
    r = d.get("rider") or {}
    rider = {k: r[k] for k in ("name", "vehicle", "plate", "photo") if r.get(k)}
    if mine and r.get("phone"):
        rider["phone"] = r["phone"]
    return {"tracking_url": d["tracking_url"], "code": str(d.get("pin") or "") if mine else "", "has_code": bool(d.get("pin")),
            "step": RIDER_STEPS.get(d.get("rider_status") or "", "booked"), "assigned": bool(r.get("name") or r.get("phone")),
            **({"rider": rider} if rider else {})}


# ── placing it ───────────────────────────────────────────────────────────────

async def _reprice(db, order: dict) -> dict:
    """The catalog's price now, saved on the order. A price the shop quoted by hand stays as quoted."""
    lines, moved = [], False
    for line in order["lines"]:
        fresh = await orders._snapshot_line(db, order["business_id"], line, utcnow())
        if fresh["unit_amount"] is not None and fresh["unit_amount"] != line["unit_amount"]:
            line, moved = {**line, "unit_amount": fresh["unit_amount"], "line_total": fresh["unit_amount"] * line["quantity"]}, True
        lines.append(line)
    return await _save(db, order, {"lines": lines, **_totals(order, lines, order["fees_total"])}, EDITABLE) if moved else order


async def place(db, token: str, expected_total: Any) -> dict:
    """The customer's own yes. They agree to the exact total on their screen, or are shown the new one first."""
    order = await orders.get_by_token(db, token)
    if order["status"] in OPEN:
        return order                                  # a second tap, or a page left open
    if order["status"] not in EDITABLE:
        raise CheckoutError("This order is closed. Ask in the chat to start a new one.", 409, "closed")
    if not order.get("details_at"):
        raise CheckoutError("Add your details first.", 422, "details")
    if not order.get("test") and await switches.stopped_for(db, order["business_id"], order["customer"].get("channel", "")):
        await _ready_but_stopped(db, order)
        raise CheckoutError("The shop isn't taking orders here right now. Your bag is saved and they know you're ready.", 409, "stopped")
    if any(line["needs_quote"] for line in order["lines"]):
        raise CheckoutError("The shop is still working out the price.", 409, "needs_quote")
    order = await code_still_good(db, await _reprice(db, order))
    if expected_total != order["total"]:
        raise CheckoutError("The total changed. Check it before you go on.", 409, "price_changed")
    done = await orders.confirm(db, order["business_id"], order["_id"], True, ACTOR)
    if done["status"] == "confirming":
        raise CheckoutError("Your order is being placed. Give it a moment.", 409, "changed")
    await _tell_team(db, done, f"New order {done['order_number']}", "Placed from the checkout page. "
                     + ("You'll be told when the payment arrives." if done["due_amount"] and await flow.offered(db, done)
                        else "Online payments aren't set up yet, so the customer can't pay. Add your payout account in Business details, under Payments."
                        if done["due_amount"] else "Nothing to pay."))
    return done


async def _ready_but_stopped(db, order: dict) -> None:
    """Once per order: a customer was ready to pay while checkout was paused or off for their chat app."""
    won = await db[ORDERS].find_one_and_update({"_id": order["_id"], "stopped_told_at": None}, {"$set": {"stopped_told_at": utcnow()}})
    if won:
        await _tell_team(db, order, f"A customer can't check out: {order['order_number']}",
                         "They were ready to pay, but checkout is paused or off for their chat app. Turn it back on in "
                         "Settings, Business details, Selling, or reply in the chat.")


async def choose_on_delivery(db, token: str) -> dict:
    """Paying on delivery was taken away: every payment goes through Squad. Kept for pages still open from before."""
    await orders.get_by_token(db, token)
    raise CheckoutError("Paying on delivery isn't available. Pay online on this page instead.", 410, "no_on_delivery")


async def claim_payment(db, token: str) -> dict:
    """"I've sent it" belonged to paying the shop's own account, which was taken away. Squad confirms payments itself."""
    await orders.get_by_token(db, token)
    raise CheckoutError("Pay online on this page. The payment is confirmed by itself, so there's nothing to tell the shop.", 410, "no_claim")


async def ask_return(db, token: str, raw: Any) -> dict:
    """The customer asks; the shop decides. Nothing goes back on sale and no money moves because of this."""
    order, raw = await orders.get_by_token(db, token), raw if isinstance(raw, dict) else {}
    line = next((x for x in order["lines"] if x["id"] == raw.get("line_id")), None)
    if not line:
        raise CheckoutError("Choose the item you want to return.", 404, "unknown_line")
    reason, note = RETURN_REASONS.get(str(raw.get("reason") or "")), re.sub(r"\s+", " ", str(raw.get("note") or "")).strip()[:200]
    if not reason:
        raise CheckoutError("Tell the shop why.", 422, "reason", {"reason": "Choose a reason"})
    if raw.get("reason") == "other" and len(note) < 3:
        raise CheckoutError("Tell the shop why.", 422, "reason", {"note": "Say what's wrong"})
    wants = raw.get("wants") if raw.get("wants") in ("exchange", "refund") else ""
    photos = await _photos(db, order, raw.get("photos"))
    left = _can_return(line, await returns.list_returns(db, order["business_id"], order["_id"]))
    qty = raw.get("quantity", 1)
    if order["status"] not in (*OPEN, COMPLETED) or not left:
        raise CheckoutError("This can't be returned from here. Ask in the chat.", 409, "not_returnable")
    if not isinstance(qty, int) or isinstance(qty, bool) or not 1 <= qty <= left:
        raise CheckoutError(f"Choose between 1 and {left}.", 422, "quantity", {"quantity": f"Choose between 1 and {left}"})
    done = await returns.request_return(db, order["business_id"], order["_id"], line["id"], qty,
                                        reason if not note else note if raw["reason"] == "other" else f"{reason}. {note}", ACTOR,
                                        {"wants": wants, "photos": photos})
    await _tell_team(db, order, f"Return asked for {order['order_number']}",
                     f"{returns.item_name(order, done)}: {done['reason'].rstrip('.')}. {WANTS.get(wants, '')}{'Photos attached. ' if photos else ''}Approve or reject it on the order.")
    return await orders.get_order(db, order["business_id"], order["_id"])


# ── photos of what's wrong ───────────────────────────────────────────────────

RETURN_PHOTOS = "order_return_photos"
PHOTOS_EACH, PHOTOS_PER_ORDER, PHOTO_BYTES = 4, 16, 10 * 1024 * 1024
WANTS = {"exchange": "They'd like an exchange. ", "refund": "They'd like their money back. "}


async def add_photo(db, token: str, data: bytes) -> dict:
    """Kept as a clean JPEG: the location and phone details inside the original are not saved."""
    order = await orders.get_by_token(db, token)
    asked = await returns.list_returns(db, order["business_id"], order["_id"])
    if order["status"] not in (*OPEN, COMPLETED) or not any(_can_return(line, asked) for line in order["lines"]):
        raise CheckoutError("There is nothing to return on this order.", 409, "not_returnable")
    if not data or len(data) > PHOTO_BYTES:
        raise CheckoutError("Choose a photo smaller than 10 MB.", 422, "photo", {"photos": "Choose a photo smaller than 10 MB"})
    if await db[RETURN_PHOTOS].count_documents({"order_id": order["_id"]}) >= PHOTOS_PER_ORDER:
        raise CheckoutError("That's enough photos. Send any others in the chat.", 409, "photo")
    from app.agents.inbox.pictures import _as_jpeg
    from app.utils.s3_upload import upload_bytes
    try:
        clean = await asyncio.get_running_loop().run_in_executor(None, _as_jpeg, data)
    except Exception:
        raise CheckoutError("That file isn't a photo we can open.", 422, "photo", {"photos": "That file isn't a photo we can open"})
    doc = {"_id": secrets.token_hex(16), "order_id": order["_id"], "business_id": order["business_id"], "at": utcnow(),
           "url": await upload_bytes(clean, folder=f"order-returns/{order['business_id']}", resource_type="image")}
    await db[RETURN_PHOTOS].insert_one(doc)
    return {"id": doc["_id"]}


async def _photos(db, order: dict, ids: Any) -> list[str]:
    """Only photos sent from this order's own page."""
    ids = [str(i) for i in ids[:PHOTOS_EACH]] if isinstance(ids, list) else []
    rows = {r["_id"]: r["url"] for r in await db[RETURN_PHOTOS].find({"_id": {"$in": ids}, "order_id": order["_id"]}).to_list(PHOTOS_EACH)} if ids else {}
    return [rows[i] for i in dict.fromkeys(ids) if i in rows]


# ── cancelling ───────────────────────────────────────────────────────────────

CANCEL_REASONS = {"mistake": "I ordered the wrong thing", "slow": "It's taking too long", "other_shop": "I found another one",
                  "changed": "I changed my mind", "other": "Something else"}


def _cancel_way(order: dict) -> str:
    """"now": it closes at once. "ask": money or work is in it, so the shop decides. "": too late, or already asked."""
    if order["status"] in EDITABLE:
        return "now"
    if order["status"] not in OPEN or (order.get("cancel_request") or {}).get("status") == "asked":
        return ""
    if any(line["fulfilment_status"] in (FULFILLED, RETURNED) for line in order["lines"]) or progress.stage(order) in (ON_THE_WAY, DELIVERY_FAILED):
        return ""
    untouched = order["status"] == CONFIRMED and order["fulfilment_status"] in (NOT_STARTED, QUEUED)
    return "now" if untouched and not order["paid_amount"] and not order.get("payment_claimed_at") else "ask"


def _asked_to_cancel(order: dict) -> Optional[dict]:
    asked = order.get("cancel_request")
    return {"status": asked["status"], "note": asked.get("note", ""), "at": iso(asked["at"])} if asked and order["status"] in OPEN else None


async def ask_cancel(db, token: str, raw: Any) -> dict:
    order, raw = await flow.refresh(db, await orders.get_by_token(db, token)), raw if isinstance(raw, dict) else {}
    reason = CANCEL_REASONS.get(str(raw.get("reason") or ""))
    if not reason:
        raise CheckoutError("Choose a reason.", 422, "reason", {"reason": "Choose a reason"})
    if order["status"] in (CANCELLED, EXPIRED) or (order.get("cancel_request") or {}).get("status") == "asked":
        return order                                            # a second tap
    way = _cancel_way(order)
    if way == "now" and await db[PAYMENTS].find_one({"order_id": order["_id"], "status": PENDING, "online": {"$exists": True}}):
        way = "ask"                                             # a payment may be on its way to the shop
    if not way:
        raise CheckoutError("It's too late to cancel here. Ask in the chat, or return it once it arrives.", 409, "too_late")
    if way == "now":
        done = await orders.cancel(db, order["business_id"], order["_id"], reason, ACTOR, "customer")
        if done.get("confirmed_at"):
            await _tell_team(db, done, f"{done['order_number']} was cancelled", f"The customer cancelled it before paying: {reason}.")
        return done
    saved = await _save(db, order, {"cancel_request": {"status": "asked", "reason": reason, "at": utcnow()}}, OPEN)
    await orders._log(db, saved, "cancel_asked", ACTOR, {"reason": reason})
    await _tell_team(db, saved, f"{saved['order_number']}: the customer wants to cancel", f"{reason}. Cancel it or keep it on the order.")
    return saved


async def reopen(db, token: str) -> dict:
    """"Add more items" / going back from the pay page: put the placed-but-unpaid order back to editable, so the
    customer keeps the same order instead of starting a new one. Refuses once a payment or real work is in it."""
    order = await orders.get_by_token(db, token)
    return await orders.reopen(db, order["business_id"], order["_id"], ACTOR)


async def received(db, token: str, got: bool, note: Any = "") -> dict:
    """The customer's own answer on their order page: it arrived, or it hasn't."""
    order = await orders.get_by_token(db, token)
    if got:
        return await receipt.confirm(db, order, receipt.BY_CUSTOMER, ACTOR)
    return await receipt.dispute(db, order, str(note or ""), ACTOR)


async def _tell_team(db, order: dict, title: str, text: str) -> None:
    """The chat comes back to the top for the team, and the owner's bell rings. Never breaks the order."""
    ref = order.get("source_ref") or ""
    if order.get("source") != "onebox" or not ObjectId.is_valid(ref):
        return
    try:
        from app.agents.inbox.agent import notify_needs_reply
        from app.agents.inbox.entities import CONVERSATIONS
        conv = await db[CONVERSATIONS].find_one_and_update(
            {"_id": ObjectId(ref), "workspace_id": order["business_id"]},
            {"$set": {"needs_human": True, "handoff_reason": f"{title}. {text}"}}, return_document=ReturnDocument.AFTER)
        if conv:
            await notify_needs_reply(db, order["business_id"], conv, title, text, email=False)
    except Exception as e:
        print(f"[Checkout] alert for {order['order_number']} failed: {type(e).__name__}: {e}", flush=True)
