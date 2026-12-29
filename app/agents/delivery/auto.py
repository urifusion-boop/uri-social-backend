"""Riders booked for the shop, so a busy shop never has to book each one by hand.

Every rule is the shop's own, in Delivery settings: whether Uri books riders at all (`auto_book`), how long after the
payment (`packing_minutes`, any number of minutes from 0, "straight away", to a day), and whether only while the shop
is open (`only_when_open`, its pickup hours, when it set them). With no packing time the rider is booked the moment the
payment is confirmed (`right_away`); otherwise at payment time plus the packing time, which the quick check below picks
up within seconds. A change to the settings applies to orders already waiting. Nothing is booked twice: an order that
already has, or once had, a booking is left to the shop.

When something is missing (the pickup address, the customer's phone, enough delivery balance) nothing is booked: the
owner is told once what to fix, and the next check after the fix books it. If Chowdeck refuses, it is tried again a
few times and then left to the shop with a note."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from app.agents.catalog.models import utcnow
from app.agents.orders.models import DELIVERY_FAILED, FULFILLED, ON_THE_WAY, OPEN, ORDERS, PAID, PAYMENTS, RETURNED
from app.agents.orders.progress import stage, way

from . import balance
from .models import JOBS, SETTINGS, DeliveryError

import asyncio

FIELD = "auto_rider"                 # on the order: where its automatic booking stands
ACTOR = "uri-auto"
# Where a new shop starts, until it chooses: booked straight away, only while open. Each is the shop's to change.
DEFAULT_PACKING = 0                  # minutes between the payment and the rider being booked
DEFAULT_ONLY_WHEN_OPEN = True
CHECK_SECONDS = 15                   # how often waiting orders are looked at; the paid moment itself books at once
MOST_PACKING = 24 * 60
CHOWDECK_TRIES = 3
LOOK_AGAIN = timedelta(minutes=2)    # something the shop has to fix: checked again on every pass
TRY_AGAIN = timedelta(minutes=10)    # Chowdeck said no
TOP_UP_AGAIN = timedelta(minutes=30)
BATCH = 50
TOO_OLD = timedelta(hours=6)         # first seen this long after its last change: it was paid before booking was automatic

PROBLEMS = {
    "no_address": "it has no delivery address. Add the customer's address on the order",
    "no_phone": "the customer's phone number is missing. Add it on the order so the rider can reach them",
    "not_set_up": "delivery isn't set up. Add your pickup address in Delivery settings",
    "low_balance": "your delivery balance is too low. Top it up in Delivery settings",
}


def _naive(at: Optional[datetime]) -> datetime:
    at = at or datetime.min
    return at.astimezone(timezone.utc).replace(tzinfo=None) if at.tzinfo else at


def is_on(s: dict) -> bool:
    return bool(s.get("enabled")) and s.get("auto_book", True) is not False


def only_when_open(s: dict) -> bool:
    return s.get("only_when_open", DEFAULT_ONLY_WHEN_OPEN) is not False


def packing(s: dict) -> timedelta:
    minutes = s.get("packing_minutes")
    return timedelta(minutes=DEFAULT_PACKING if minutes is None else minutes)


def clean_packing(value) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= MOST_PACKING:
        raise DeliveryError("Packing time is a number of minutes, from 0 to 1,440.", 400, "bad_packing")
    return value


async def readiness(db, business_id: str, s: dict) -> list[str]:
    """What the shop still has to add before riders can be booked by themselves."""
    from app.core.config import settings
    missing = []
    if not s.get("pickup_address"):
        missing.append("Your pickup address")
    if not s.get("pickup_name") or not s.get("pickup_phone"):
        missing.append("A contact name and phone number for the rider")
    # No shop delivery balance any more: the customer pays delivery at checkout and Uri pays the rider
    # from its own Chowdeck wallet, so there's nothing for the shop to top up before riders can book.
    if not getattr(settings, "CHOWDECK_API_KEY", ""):
        missing.append("Chowdeck switched on by Uri")
    return missing


async def opens_at(db, business_id: str, now: datetime) -> Optional[datetime]:
    """None while the shop is open (or never set its hours); otherwise when it next opens, in UTC without a zone."""
    from app.agents.checkout import pickup
    hours = await pickup.read(db, business_id)
    if not hours["days"]:
        return None
    local = pickup._aware(now).astimezone(pickup.ZONE)
    for ahead in range(8):
        day = local + timedelta(days=ahead)
        if day.weekday() not in hours["days"]:
            continue
        start, end = pickup._at(day, hours["from"]), pickup._at(day, hours["to"])
        if ahead == 0 and start <= local < end:
            return None
        if local < start:
            return start.astimezone(timezone.utc).replace(tzinfo=None)
    return None


ORDERS_PAGE = "/workspace/?tab=messages&view=orders"


async def _tell(db, order: dict, title: str, text: str) -> None:
    """The owner's bell, opening the orders page. Never stops the check."""
    try:
        from app.agents.inbox.agent import _owner_of
        from app.services.brand_notifier import notify_in_app
        if user_id := await _owner_of(db, order["business_id"]):
            await notify_in_app(db, user_id, order["business_id"], "delivery", title, text, ORDERS_PAGE)
    except Exception as e:
        print(f"[Delivery] {order['business_id']} not told about {order['order_number']}: {type(e).__name__}: {e}", flush=True)


async def _mark(db, order: dict, **fields) -> None:
    await db[ORDERS].update_one({"_id": order["_id"]}, {"$set": {f"{FIELD}.{k}": v for k, v in fields.items()}})


async def _paid_at(db, order: dict, state: dict) -> datetime:
    """When the order was paid: noted at that moment, else the payment's own confirmation, else its last change."""
    if state.get("paid_at"):
        return _naive(state["paid_at"])
    rows = await db[PAYMENTS].find({"order_id": order["_id"], "status": PAID}).sort("confirmed_at", -1).limit(1).to_list(1)
    at = rows and (rows[0].get("confirmed_at") or rows[0].get("applied_at"))
    return _naive(at or order.get("updated_at"))


async def settings_changed(db, business_id: str) -> None:
    """New packing time or opening-hours rule: orders already waiting are looked at again on the next check."""
    await db[ORDERS].update_many({"business_id": business_id, f"{FIELD}.done": {"$ne": True},
                                  f"{FIELD}.state": {"$in": ["packing", "closed"]}},
                                 {"$unset": {f"{FIELD}.next_at": ""}})


async def balance_added(db, business_id: str) -> int:
    """Money just went into the delivery balance: riders held back for a low balance are tried on the next quick
    check (seconds away), not in up to half an hour. Returns how many orders were waiting for it."""
    done = await db[ORDERS].update_many({"business_id": business_id, f"{FIELD}.done": {"$ne": True},
                                         f"{FIELD}.told": "low_balance"}, {"$unset": {f"{FIELD}.next_at": ""}})
    return done.modified_count


def where(order: dict) -> Optional[dict]:
    """Where the automatic booking of this order stands, for the owner's order screen. None when Uri never tried."""
    state = order.get(FIELD) or {}
    if not state.get("state") or state["state"] in ("not_needed", "paid_before"):
        return None
    return {"state": state["state"], "problem": state.get("told") if state["state"] == "waiting" else "",
            "tries": state.get("tries", 0), "most_tries": CHOWDECK_TRIES, "next_at": state.get("next_at"),
            "error": state.get("error", "") if state["state"] in ("retrying", "gave_up") else ""}


async def _one(db, s: dict, order: dict, relay, now: datetime) -> str:
    from . import service
    state = order.get(FIELD) or {}
    if way(order) != "delivery" or order.get("pay_on_delivery") or stage(order) in (ON_THE_WAY, FULFILLED, DELIVERY_FAILED, RETURNED):
        await _mark(db, order, done=True, state="not_needed")
        return "not_needed"
    if await db[JOBS].find_one({"order_id": order["_id"], "created_by": {"$ne": ACTOR}}):
        await _mark(db, order, done=True, state="shop_booked")        # booked (or once cancelled) by hand: theirs
        return "shop_booked"
    if not state.get("seen_at") and _naive(order.get("updated_at")) < now - TOO_OLD:
        await _mark(db, order, done=True, state="paid_before")       # paid before this was on: never a surprise rider
        return "paid_before"
    if not state.get("seen_at"):
        state = {**state, "seen_at": now}
        await _mark(db, order, seen_at=now)
    due = await _paid_at(db, order, state) + packing(s)
    if due > _naive(now):
        await _mark(db, order, next_at=due, state="packing")
        return "packing"
    if only_when_open(s) and (opening := await opens_at(db, order["business_id"], now)) is not None:
        await _mark(db, order, next_at=opening, state="closed")
        return "closed"
    try:
        job = await service.book(db, order["business_id"], order["_id"], ACTOR, relay)
    except DeliveryError as e:
        reason = e.reason or "failed"
        if reason == "already_booked":
            await _mark(db, order, done=True, state="shop_booked")
            return reason
        if reason in ("not_open", "test_order"):
            await _mark(db, order, done=True, state="not_needed")
            return reason
        if reason in PROBLEMS:
            if state.get("told") != reason:
                await _tell(db, order, f"Rider not booked for {order['order_number']}",
                            f"{order['order_number']} is paid, but {PROBLEMS[reason]}. The rider is booked by itself once it's fixed.")
            await _mark(db, order, state="waiting", told=reason, error="",
                        next_at=now + (TOP_UP_AGAIN if reason == "low_balance" else LOOK_AGAIN))
            return reason
        tries = state.get("tries", 0) + 1
        if tries >= CHOWDECK_TRIES:
            await _tell(db, order, f"Book the rider for {order['order_number']}",
                        f"Chowdeck couldn't take {order['order_number']} after {tries} tries ({str(e)[:160]}). "
                        "Book the rider from the order when you're ready. You haven't been charged.")
            await _mark(db, order, done=True, state="gave_up", tries=tries, error=str(e)[:300])
            return "gave_up"
        await _mark(db, order, state="retrying", tries=tries, error=str(e)[:300], next_at=now + TRY_AGAIN)
        return "retrying"
    await _mark(db, order, done=True, state="booked", job_id=job["_id"], booked_at=now)
    charged = job.get("charged") or job.get("price") or 0
    await _tell(db, order, f"Rider booked for {order['order_number']}",
                f"A Chowdeck rider is booked for {order['order_number']}"
                + (f", ₦{charged / 100:,.0f} from your delivery balance" if charged else "") + ". We'll tell you when the rider is assigned.")
    return "booked"


_RUNNING: set = set()


def right_away(db, order_id: str) -> None:
    """The order has just been paid: book its rider now rather than at the next check. Never holds up the payment."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(paid_now(db, order_id))
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)


async def paid_now(db, order_id: str, relay=None, now: Optional[datetime] = None) -> Optional[str]:
    from app.core.config import settings
    from . import service
    try:
        if relay is None and not getattr(settings, "CHOWDECK_API_KEY", ""):
            return None
        order = await db[ORDERS].find_one({"_id": order_id})
        if not order or order.get("test") or order["payment_status"] != PAID or order["status"] not in OPEN:
            return None
        now = now or utcnow()
        await db[ORDERS].update_one({"_id": order_id, f"{FIELD}.paid_at": {"$exists": False}}, {"$set": {f"{FIELD}.paid_at": now}})
        s = await service.get_settings(db, order["business_id"])
        if not is_on(s) or (order.get(FIELD) or {}).get("done"):
            return None
        if relay is None:
            from .chowdeck import default_client
            relay = default_client()
        return await _one(db, s, await db[ORDERS].find_one({"_id": order_id}), relay, now)
    except Exception as e:                      # the quick check tries again
        print(f"[Delivery] booking the rider for {order_id} at payment failed: {type(e).__name__}: {e}", flush=True)
        return None


async def sweep(db, relay, now: Optional[datetime] = None) -> dict:
    """One pass over every shop with automatic booking on. Returns how many orders ended up where."""
    now, seen = now or utcnow(), {}
    async for s in db[SETTINGS].find({"enabled": True, "auto_book": {"$ne": False}}):
        rows = await db[ORDERS].find({
            "business_id": s["_id"], "status": {"$in": list(OPEN)}, "payment_status": PAID, "test": {"$ne": True},
            "delivery.method": {"$ne": "pickup"}, f"{FIELD}.done": {"$ne": True},
            "$or": [{f"{FIELD}.next_at": {"$exists": False}}, {f"{FIELD}.next_at": {"$lte": now}}]}).limit(BATCH).to_list(BATCH)
        for order in rows:
            try:
                got = await _one(db, s, order, relay, now)
            except Exception as e:                  # one order never stops the others
                print(f"[Delivery] automatic booking of {order.get('order_number')} failed: {type(e).__name__}: {e}", flush=True)
                got = "error"
            seen[got] = seen.get(got, 0) + 1
    return seen
