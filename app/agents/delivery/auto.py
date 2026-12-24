"""Riders booked by themselves, so a busy shop never has to book each one by hand.

On by default; the shop can switch it off and book every rider itself, as before. A paid order that goes out by
delivery gets its rider once the shop's packing time has passed, and only while the shop is open (its pickup hours,
when it set them). Nothing is booked twice: an order that already has, or once had, a booking is left to the shop.

When something is missing (the pickup address, the customer's phone, enough delivery balance) nothing is booked: the
owner is told once what to fix, and the next check after the fix books it. If Chowdeck refuses, it is tried again a
few times and then left to the shop with a note."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from app.agents.catalog.models import utcnow
from app.agents.orders.models import DELIVERY_FAILED, FULFILLED, ON_THE_WAY, OPEN, ORDERS, PAID, RETURNED
from app.agents.orders.progress import stage, way

from . import balance
from .models import JOBS, SETTINGS, DeliveryError

FIELD = "auto_rider"                 # on the order: where its automatic booking stands
ACTOR = "uri-auto"
DEFAULT_PACKING = 30                 # minutes between the payment and the rider being booked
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
    if await balance.get(db, business_id) <= 0:
        missing.append("Money in your delivery balance")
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


async def _tell(db, order: dict, title: str, text: str) -> None:
    """The owner's bell. Never stops the check."""
    try:
        from app.agents.inbox.agent import _owner_of
        from app.services.brand_notifier import notify_in_app
        if user_id := await _owner_of(db, order["business_id"]):
            await notify_in_app(db, user_id, order["business_id"], "delivery", title, text, "/workspace")
    except Exception as e:
        print(f"[Delivery] {order['business_id']} not told about {order['order_number']}: {type(e).__name__}: {e}", flush=True)


async def _mark(db, order: dict, **fields) -> None:
    await db[ORDERS].update_one({"_id": order["_id"]}, {"$set": {f"{FIELD}.{k}": v for k, v in fields.items()}})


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
        state = {"seen_at": now, "next_at": now + packing(s)}
        await _mark(db, order, **state)
        if packing(s):
            return "packing"
    if (opening := await opens_at(db, order["business_id"], now)) is not None:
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
            await _mark(db, order, state="waiting", told=reason, next_at=now + (TOP_UP_AGAIN if reason == "low_balance" else LOOK_AGAIN))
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
    return "booked"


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
