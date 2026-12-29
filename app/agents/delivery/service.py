"""Price, book, track and cancel a rider for an Onebox order.

Order of money moves when booking: price the route fresh, charge the business's delivery balance, then ask
Chowdeck for the rider. If Chowdeck says no, the charge is refunded. One rider per order at a time, held by
a lock row keyed on the order id, so two taps on "Book rider" can't book (or charge) twice."""
from __future__ import annotations

import random
import uuid
from fractions import Fraction
from math import ceil
from typing import Optional

from pymongo.errors import DuplicateKeyError

from app.agents.catalog.models import utcnow
from app.agents.orders import service as orders
from app.agents.orders.models import DELIVERY_FAILED, FULFILLED, ON_THE_WAY, OPEN, ORDERS, PAID, OrderError

from . import balance
from .chowdeck import local_phone
from .models import (
    ACTIVE, AWAITING_PICKUP, BOOKING, CANCELLABLE, CANCELLED, CONFIG, FAILED, IN_TRANSIT, JOBS, LOCKS, PREPARING, REJECTED, SETTINGS, SUCCESS, TERMINAL,
    DeliveryError,
)

DEFAULT_MARGIN_PCT = 10
DEFAULT_ITEM_TYPE = "Package"


# ── settings and price ───────────────────────────────────────────────────────

def _default_margin() -> float:
    """The fallback margin when an admin hasn't set one: the deploy's DELIVERY_MARGIN_PCT, else the built-in 10%."""
    from app.core.config import settings
    value = getattr(settings, "DELIVERY_MARGIN_PCT", DEFAULT_MARGIN_PCT)
    return DEFAULT_MARGIN_PCT if value is None else float(value)


async def margin_pct(db) -> float:
    """Uri's markup on Chowdeck's price, as a percent. Set by a platform admin and read live (no deploy); until one is
    set it falls back to the deploy setting, then the built-in default. A find is nothing next to the Chowdeck call it
    sits beside, so there is no cache to go stale and mis-price money."""
    doc = await db[CONFIG].find_one({"_id": "global"})
    if doc and doc.get("margin_pct") is not None:
        return float(doc["margin_pct"])
    return _default_margin()


async def get_delivery_config(db) -> dict:
    """What the admin screen shows: the live margin, the fallback it would use, and who last changed it."""
    doc = await db[CONFIG].find_one({"_id": "global"}) or {}
    return {
        "margin_pct": float(doc["margin_pct"]) if doc.get("margin_pct") is not None else _default_margin(),
        "default_margin_pct": _default_margin(),
        "is_custom": doc.get("margin_pct") is not None,
        "updated_at": doc.get("updated_at"),
        "updated_by": doc.get("updated_by", ""),
    }


async def set_delivery_margin(db, pct, actor: str) -> dict:
    """An admin sets Uri's delivery margin. Takes effect on the next quote, no deploy."""
    try:
        value = float(pct)
    except (TypeError, ValueError):
        raise DeliveryError("Enter the margin as a number, like 10 or 12.5.", 400, "bad_margin")
    if not 0 <= value <= 100:
        raise DeliveryError("The delivery margin has to be between 0 and 100 percent.", 400, "bad_margin")
    await db[CONFIG].update_one(
        {"_id": "global"},
        {"$set": {"margin_pct": value, "updated_at": utcnow(), "updated_by": actor or ""}},
        upsert=True,
    )
    return await get_delivery_config(db)


def customer_price(chowdeck_amount: int, pct: float) -> int:
    """What the business pays: Chowdeck's price plus Uri's margin, rounded up to a whole naira (kobo out)."""
    exact = Fraction(chowdeck_amount) * (100 + Fraction(str(pct))) / 100
    return ceil(exact / 100) * 100


async def get_settings(db, business_id: str) -> dict:
    from .auto import DEFAULT_ONLY_WHEN_OPEN, DEFAULT_PACKING
    doc = await db[SETTINGS].find_one({"_id": business_id}) or {"_id": business_id, "enabled": False}
    return {"auto_book": True, "packing_minutes": DEFAULT_PACKING, "only_when_open": DEFAULT_ONLY_WHEN_OPEN, **doc}


_SWITCHES = ("enabled", "auto_book", "only_when_open")


async def save_settings(db, business_id: str, body: dict) -> dict:
    """Changes only what was sent; everything else stays as it was."""
    from .auto import clean_packing, settings_changed
    had = await get_settings(db, business_id)
    for key in _SWITCHES:
        if key in body and not isinstance(body[key], bool):
            raise DeliveryError(f"{key} must be true or false.", 400, f"bad_{key}")
    def text(key: str, most: int) -> str:
        return str(body[key] if key in body else had.get(key) or "").strip()[:most]
    enabled = body["enabled"] if "enabled" in body else bool(had.get("enabled"))
    address, name, phone = text("pickup_address", 300), text("pickup_name", 120), text("pickup_phone", 40)
    if enabled and not (address and name and phone):
        raise DeliveryError("Add the pickup address, a contact name and a phone number to turn delivery on.", 400, "incomplete")
    doc = {"enabled": enabled, "pickup_address": address, "pickup_name": name,
           "pickup_phone": local_phone(phone) if phone else "",
           "item_type": text("item_type", 60) or DEFAULT_ITEM_TYPE, "updated_at": utcnow(),
           "auto_book": body.get("auto_book", had["auto_book"]),
           "only_when_open": body.get("only_when_open", had["only_when_open"]),
           "packing_minutes": clean_packing(body["packing_minutes"]) if "packing_minutes" in body else had["packing_minutes"]}
    await db[SETTINGS].update_one({"_id": business_id}, {"$set": doc}, upsert=True)
    if any(doc[k] != had.get(k) for k in ("auto_book", "only_when_open", "packing_minutes", "enabled")):
        await settings_changed(db, business_id)
    return await get_settings(db, business_id)


async def _ready_settings(db, business_id: str) -> dict:
    s = await get_settings(db, business_id)
    if not (s.get("enabled") and s.get("pickup_address")):
        raise DeliveryError("Turn on delivery and add your pickup address first.", 409, "not_set_up")
    return s


async def quote(db, business_id: str, dropoff_address: str, relay) -> dict:
    dropoff = (dropoff_address or "").strip()
    if not dropoff:
        raise DeliveryError("Add the delivery address first.", 400, "no_address")
    s = await _ready_settings(db, business_id)
    q = await _price(relay, s["pickup_address"], dropoff)
    return {"price": customer_price(q["amount"], await margin_pct(db)), "currency": "NGN", "chowdeck_amount": q["amount"],
            "fee_id": q["fee_id"], "pickup_address": s["pickup_address"], "dropoff_address": dropoff}


async def _price(relay, pickup: str, dropoff: str) -> dict:
    from .chowdeck import ChowdeckError
    try:
        return await relay.quote(pickup, dropoff)
    except ChowdeckError as e:
        raise DeliveryError(f"Couldn't price that delivery: {e}", 502, "quote_failed") from e


# ── booking ──────────────────────────────────────────────────────────────────

async def _order(db, business_id: str, order_id: str) -> dict:
    try:
        return await orders.get_order(db, business_id, order_id)
    except OrderError as e:
        raise DeliveryError(e.detail, e.status, e.reason or "not_found") from e


def _dropoff_contact(order: dict) -> dict:
    d, c = order.get("delivery") or {}, order.get("customer") or {}
    phone = d.get("phone") or c.get("phone") or ""
    if not phone:
        raise DeliveryError("Add the customer's phone number so the rider can reach them.", 400, "no_phone")
    return {"name": (d.get("recipient") or c.get("name") or "Customer")[:120], "phone": local_phone(phone)}


async def _end(db, job: dict, fields: dict) -> dict:
    await db[JOBS].update_one({"_id": job["_id"]}, {"$set": {**fields, "updated_at": utcnow()}, "$unset": {"cancelling": ""}})
    await db[LOCKS].delete_one({"_id": job["order_id"], "job_id": job["_id"]})
    return await db[JOBS].find_one({"_id": job["_id"]})


async def _move(db, job: dict, fields: dict) -> bool:
    """What Chowdeck reports, written only if the booking is still where this check found it and nobody is cancelling
    it. A check that read the booking before a cancel (the tracker, Chowdeck's webhook) can't write over the cancel."""
    done = await db[JOBS].update_one({"_id": job["_id"], "status": job["status"], "cancelling": {"$ne": True}},
                                     {"$set": {**fields, "updated_at": utcnow()}})
    if done.modified_count and fields.get("status") in TERMINAL:
        await db[LOCKS].delete_one({"_id": job["order_id"], "job_id": job["_id"]})
    return bool(done.modified_count)


async def book(db, business_id: str, order_id: str, actor: str, relay) -> dict:
    from .chowdeck import ChowdeckError
    order = await _order(db, business_id, order_id)
    if order["status"] not in OPEN:
        raise DeliveryError("Only a confirmed order can be sent out for delivery.", 409, "not_open")
    if order.get("test"):
        raise DeliveryError("This is a test order, so no rider is booked for it.", 409, "test_order")
    address = ((order.get("delivery") or {}).get("address") or "").strip()
    if not address:
        raise DeliveryError("This order has no delivery address yet.", 400, "no_address")
    s = await _ready_settings(db, business_id)
    dropoff = _dropoff_contact(order)
    if await db[LOCKS].find_one({"_id": order_id}):
        raise DeliveryError("A rider is already booked for this order.", 409, "already_booked")

    q = await _price(relay, s["pickup_address"], address)
    price = customer_price(q["amount"], await margin_pct(db))
    job = {"_id": uuid.uuid4().hex, "business_id": business_id, "order_id": order_id, "provider": "chowdeck",
           "status": BOOKING, "price": price, "chowdeck_amount": q["amount"], "fee_id": q["fee_id"],
           "pickup_address": s["pickup_address"], "dropoff_address": address, "created_by": actor,
           "created_at": utcnow(), "updated_at": utcnow()}
    try:
        await db[LOCKS].insert_one({"_id": order_id, "job_id": job["_id"], "business_id": business_id, "created_at": utcnow()})
    except DuplicateKeyError:
        raise DeliveryError("A rider is already booked for this order.", 409, "already_booked")
    await db[JOBS].insert_one(job)

    # The customer already paid the delivery fee and the split sent it to Uri, so there's no shop balance
    # to charge: Uri pays Chowdeck for the rider from its own Chowdeck wallet when the booking is created.
    pin = random.randint(1000, 9999)
    our_ref = f"uri-{job['_id']}"
    try:
        made = await relay.create(fee_id=q["fee_id"], reference=our_ref, item_type=s.get("item_type") or DEFAULT_ITEM_TYPE,
                                  pickup_contact={"name": s["pickup_name"], "phone": s["pickup_phone"]},
                                  dropoff_contact=dropoff, note=(order.get("delivery") or {}).get("instructions", ""), pin=pin)
    except ChowdeckError as e:
        made = await _booked_anyway(relay, our_ref) if e.status == 0 else None
        if made:
            return await _finish_booking(db, business_id, order_id, actor, job, price, made, pin)
        # Nothing was charged to the shop (Uri's wallet only pays Chowdeck on a successful booking), so
        # there is nothing to refund here; just mark the job failed.
        await _end(db, job, {"status": FAILED, "failure": str(e)[:300]})
        raise DeliveryError(f"Chowdeck couldn't book a rider: {e}. No money has moved.", 502, "chowdeck_failed") from e
    return await _finish_booking(db, business_id, order_id, actor, job, price, made, pin)


async def _booked_anyway(relay, reference: str) -> Optional[dict]:
    """The connection dropped mid-booking: Chowdeck may still have booked (and charged Uri for) the rider."""
    from .chowdeck import ChowdeckError
    try:
        found = await relay.get(reference)
    except ChowdeckError:
        return None
    return found if found.get("status") in ACTIVE else None


async def _finish_booking(db, business_id: str, order_id: str, actor: str, job: dict, price: int, made: dict, pin: int) -> dict:
    pin_shown = str(made.get("delivery_pin") or pin)
    await db[JOBS].update_one({"_id": job["_id"]}, {"$set": {
        "status": made.get("status") or PREPARING, "chowdeck_reference": made["reference"], "tracking_url": made.get("tracking_url", ""),
        "delivery_pin": pin_shown, "charged": price, "booked_at": utcnow(), "updated_at": utcnow(),
        "history": [{"status": made.get("status") or PREPARING, "at": utcnow()}]}})
    await db[ORDERS].update_one({"_id": order_id}, {"$set": {
        "delivery.provider": "chowdeck", "delivery.job_id": job["_id"], "delivery.tracking_url": made.get("tracking_url", ""),
        "delivery.pin": pin_shown}})
    order = await orders.get_order(db, business_id, order_id)
    await orders._log(db, order, "delivery_booked", actor, {"job_id": job["_id"], "tracking_url": made.get("tracking_url", ""),
                                                            "pin": pin_shown, "price": price}, f"delivery_booked:{job['_id']}")
    return await db[JOBS].find_one({"_id": job["_id"]})


# ── tracking ─────────────────────────────────────────────────────────────────

async def refresh(db, job: dict, relay) -> dict:
    """Ask Chowdeck where the rider is and move the order along when that changed.

    Each step is kept on the booking (`history`) and copied onto the order (`delivery.rider`, `delivery.rider_status`)
    for the customer's page. The owner's bell rings at every step; the customer is told when a rider is assigned, when
    it has the order and when it's delivered (the last two through the order's own updates)."""
    if job["status"] in TERMINAL or job.get("cancelling") or not job.get("chowdeck_reference"):
        return job
    fresh = await relay.get(job["chowdeck_reference"])
    before, status = job["status"], fresh.get("status") or job["status"]
    rider, had = fresh.get("driver") or {}, job.get("driver") or {}
    who = (rider.get("name"), rider.get("phone"))
    new_rider = any(who) and who != (had.get("name"), had.get("phone"))
    if status == before and not (rider and rider != had):
        if fresh.get("fields") and fresh["fields"] != job.get("chowdeck_fields"):
            await db[JOBS].update_one({"_id": job["_id"]}, {"$set": {"chowdeck_fields": fresh["fields"]}})
        return job
    now = utcnow()
    fields = {"status": status, "tracking_url": fresh.get("tracking_url") or job.get("tracking_url", ""), "driver": rider or had}
    if fresh.get("fields"):
        fields["chowdeck_fields"] = fresh["fields"]
    if new_rider:
        fields["rider_at"] = now
    if not await _move(db, job, fields):
        return await db[JOBS].find_one({"_id": job["_id"]})        # it moved on meanwhile (a cancel): leave it
    if status != before:
        await db[JOBS].update_one({"_id": job["_id"]}, {"$push": {"history": {"status": status, "at": now}}})
    job = await db[JOBS].find_one({"_id": job["_id"]})
    order = await db[ORDERS].find_one({"_id": job["order_id"], "business_id": job["business_id"]})
    if not order:
        return job
    await db[ORDERS].update_one({"_id": order["_id"], "delivery.job_id": job["_id"]}, {"$set": {
        "delivery.rider": fields["driver"], "delivery.rider_status": status, "delivery.tracking_url": fields["tracking_url"]}})
    order = await db[ORDERS].find_one({"_id": order["_id"]})
    biz, oid, n = job["business_id"], job["order_id"], order["order_number"]
    if new_rider and order["status"] in OPEN and status not in TERMINAL:
        await orders._log(db, order, "delivery_rider", "chowdeck",
                          {"job_id": job["_id"], **{k: rider[k] for k in ("name", "phone", "vehicle", "plate") if rider.get(k)},
                           "tracking_url": fields["tracking_url"]}, f"delivery_rider:{job['_id']}:{who[1] or who[0]}")
        await _bell(db, order, f"Rider assigned for {n}", f"{_rider_line(rider)} is coming to pick up {n}. Have it ready.")
    if status == before:
        return job
    if status == AWAITING_PICKUP and order["status"] in OPEN:
        await _bell(db, order, f"Rider at pickup for {n}", f"The rider is at your pickup address for {n}. Hand the order over.")
    elif status == IN_TRANSIT and order["status"] in OPEN:
        track = job.get("tracking_url", "")
        await _step(db, biz, oid, ON_THE_WAY, f"Track it here: {track}" if track else "")
        await _bell(db, order, f"{n} is on its way", f"The rider has picked up {n} and is taking it to the customer.")
    elif status == SUCCESS and order["status"] in OPEN:
        if order["payment_status"] == PAID:
            await _step(db, biz, oid, FULFILLED)
        else:
            await orders._log(db, order, "delivery_status", "chowdeck", {"job_id": job["_id"], "status": status, "unpaid": True})
        await _bell(db, order, f"{n} delivered", f"Chowdeck delivered {n} to the customer.")
    elif status == REJECTED:
        # Whether Chowdeck refunds Uri for a rejected delivery isn't documented yet: the team decides the refund.
        await db[JOBS].update_one({"_id": job["_id"]}, {"$set": {"needs_review": True}})
        if order["status"] in OPEN:
            await _step(db, biz, oid, DELIVERY_FAILED)
        await _bell(db, order, f"Delivery failed for {n}", f"Chowdeck couldn't deliver {n}. Open the order to sort it out with the customer.")
    return await db[JOBS].find_one({"_id": job["_id"]})


def _rider_line(rider: dict) -> str:
    """"Tunde (0803 123 4567, motorbike ABC-123XY)", or "A rider" when Chowdeck named nobody."""
    extra = ", ".join(x for x in (rider.get("phone"), " ".join(y for y in (rider.get("vehicle"), rider.get("plate")) if y)) if x)
    return (rider.get("name") or "A rider") + (f" ({extra})" if extra else "")


async def _bell(db, order: dict, title: str, text: str) -> None:
    """The owner's bell, opening the orders page. Never stops tracking."""
    from .auto import _tell
    await _tell(db, order, title, text)


async def _step(db, business_id: str, order_id: str, status: str, note: str = "") -> None:
    """Move the whole order on; a step it has already passed (the team moved it by hand) is left alone."""
    try:
        await orders.move_on(db, business_id, order_id, status, "chowdeck", note)
    except OrderError as e:
        print(f"[Delivery] order {order_id} not moved to {status}: {e.detail}", flush=True)


async def active_job(db, business_id: str, order_id: str) -> Optional[dict]:
    lock = await db[LOCKS].find_one({"_id": order_id, "business_id": business_id})
    return lock and await db[JOBS].find_one({"_id": lock["job_id"]})


async def latest_job(db, business_id: str, order_id: str) -> Optional[dict]:
    rows = await db[JOBS].find({"business_id": business_id, "order_id": order_id}).sort("created_at", -1).to_list(1)
    return rows[0] if rows else None


async def statement(db, business_id: str, limit: int = 50) -> list[dict]:
    """The balance history, newest first. A rider charge or refund carries its booking's status, so a booking that
    failed (charged, then refunded at once) can read as "not charged" rather than as money taken and given back."""
    rows = await balance.history(db, business_id, limit)
    job_of = {r["_id"]: r["reference"].split(":", 1)[1] for r in rows
              if r.get("kind") in ("charge", "refund") and ":" in str(r.get("reference") or "")}
    found = await db[JOBS].find({"_id": {"$in": list(set(job_of.values()))}, "business_id": business_id},
                                {"status": 1}).to_list(None) if job_of else []
    status = {j["_id"]: j["status"] for j in found}
    out = []
    for r in rows:
        row = {k: r.get(k) for k in ("kind", "amount", "balance_after", "order_id", "created_at")}
        if r["_id"] in job_of:
            row["booking"] = status.get(job_of[r["_id"]])
        out.append(row)
    return out


async def cancel(db, business_id: str, order_id: str, reason: str, actor: str, relay) -> dict:
    job = await active_job(db, business_id, order_id)
    if not job:
        raise DeliveryError("There's no rider booked for this order.", 404, "no_booking")
    if job["status"] == BOOKING:
        raise DeliveryError("The rider is still being booked. Try again in a moment.", 409, "booking")
    fresh = await relay.get(job["chowdeck_reference"])
    if (fresh.get("status") or job["status"]) not in CANCELLABLE:
        if fresh.get("status") and fresh["status"] != job["status"]:
            await refresh(db, job, relay)
        raise DeliveryError("The rider has already picked this order up, so it can't be cancelled now.", 409, "picked_up")
    from .chowdeck import ChowdeckError
    # From here until it's done, status checks leave this booking alone: Chowdeck answers "cancelled" to them too.
    claimed = await db[JOBS].update_one({"_id": job["_id"], "status": {"$nin": list(TERMINAL)}}, {"$set": {"cancelling": True}})
    if not claimed.modified_count:
        raise DeliveryError("This delivery has already ended.", 409, "ended")
    try:
        await relay.cancel(job["chowdeck_reference"], reason)
    except Exception as e:
        await db[JOBS].update_one({"_id": job["_id"]}, {"$unset": {"cancelling": ""}})     # still booked: track it again
        if isinstance(e, ChowdeckError):
            raise DeliveryError(f"Chowdeck couldn't cancel the rider: {e}", 502, "cancel_failed") from e
        raise
    # The shop was never charged for the rider, so there's no shop balance to refund on cancel. Any
    # wallet refund from Chowdeck lands back in Uri's own Chowdeck wallet.
    job = await _end(db, job, {"status": CANCELLED, "cancel_reason": reason[:300], "cancelled_by": actor})
    order = await db[ORDERS].find_one({"_id": order_id})
    if order and order["status"] in OPEN:
        await orders._log(db, order, "delivery_status", actor, {"job_id": job["_id"], "status": CANCELLED})
    return job


async def call_off(db, order: dict, reason: str, actor: str, relay=None) -> None:
    """The order is being cancelled: a rider booked for it is called off and the shop's balance refunded. Once the
    rider has the parcel it's too late, and the order isn't cancelled."""
    job = await active_job(db, order["business_id"], order["_id"])
    if not job:
        return
    from .chowdeck import default_client
    try:
        await cancel(db, order["business_id"], order["_id"], reason or "Order cancelled", actor, relay or default_client())
    except DeliveryError as e:
        raise OrderError(f"{e.detail} Cancel the order once the delivery is sorted.", 409, e.reason or "rider") from e


async def poll_active(db, relay) -> int:
    """Background tracking: Chowdeck's status webhooks for Relay aren't documented, so we ask."""
    moved = 0
    for job in await db[JOBS].find({"status": {"$in": [s for s in ACTIVE if s != BOOKING]}}).to_list(500):
        try:
            before = job["status"]
            after = await refresh(db, job, relay)
            moved += after["status"] != before
        except Exception as e:
            print(f"[Delivery] tracking {job['_id']} failed: {e}", flush=True)
    return moved


async def heard_from_chowdeck(db, payload, relay) -> str:
    """Chowdeck's webhook says something changed. What it says is never taken as fact: we ask Chowdeck's API for the
    delivery with our own key, so a forged or replayed call can at most make us look again."""
    body = payload.get("payload") if isinstance(payload, dict) and isinstance(payload.get("payload"), dict) else payload
    ref = str((body or {}).get("reference") or "").strip() if isinstance(body, dict) else ""
    if not ref:
        return "no_reference"
    ours = [{"_id": ref[4:]}] if ref.startswith("uri-") else []          # the reference we gave Chowdeck when booking
    job = await db[JOBS].find_one({"$or": [{"chowdeck_reference": ref}, *ours]})
    if not job:
        return "unknown"
    if job["status"] in TERMINAL:
        return "already_done"
    after = await refresh(db, job, relay)
    return after["status"]


async def lease(db, name: str, seconds: int) -> bool:
    """True for exactly one server copy per period: every copy runs the tracker, only one should do each round."""
    from datetime import timedelta
    now = utcnow()
    try:
        await db[LOCKS].find_one_and_update({"_id": name, "until": {"$lt": now}},
                                            {"$set": {"until": now + timedelta(seconds=seconds)}}, upsert=True)
        return True
    except DuplicateKeyError:
        return False


async def check_wallet(relay, threshold: int, alert) -> bool:
    """Uri's own Chowdeck wallet pays every rider; if it runs dry, every booking fails. Tell the team early."""
    kobo = await relay.wallet_balance()
    if kobo >= threshold:
        return False
    alert(f"[Delivery] Uri's Chowdeck wallet is low: ₦{kobo / 100:,.0f} left (alert below ₦{threshold / 100:,.0f}). Top it up.")
    return True


POLL_SECONDS = 120
WALLET_CHECK_EVERY = 15          # polls, so about every 30 minutes
DEFAULT_WALLET_ALERT_NGN = 20000


async def run_tracker(get_db) -> None:
    """Started once per server. Does nothing until Uri's Chowdeck key is set."""
    import asyncio
    from app.core.config import settings
    from .chowdeck import default_client

    def alert(text: str) -> None:
        print(text, flush=True)
        try:
            import sentry_sdk
            sentry_sdk.capture_message(text, level="warning")
        except Exception:
            pass

    from .auto import CHECK_SECONDS
    # Ticks every few seconds so a rider due now is booked now; each job below keeps its own pace through its lease.
    while True:
        await asyncio.sleep(CHECK_SECONDS)
        try:                                      # paid top-ups nobody confirmed (needs Squad, not Chowdeck)
            from .payments import DeliveryTopups
            db = get_db()
            if await lease(db, "tracker:topups", POLL_SECONDS - 10):
                await DeliveryTopups(db).catch_up()
        except Exception as e:
            print(f"[Delivery] top-up check failed: {e}", flush=True)
        try:                                      # customers who haven't said whether their order arrived
            from app.agents.orders import receipt
            db = get_db()
            if await lease(db, "tracker:receipts", POLL_SECONDS - 10):
                got = await receipt.sweep(db)
                if any(got.values()):
                    print(f"[Orders] receipts: {got}", flush=True)
        except Exception as e:
            print(f"[Orders] receipt check failed: {e}", flush=True)
        try:                                      # shops whose bank account Squad couldn't link when they saved it
            from app.agents.checkout.payments import accounts
            db = get_db()
            if await lease(db, "tracker:payout-links", int(accounts.LINK_AGAIN.total_seconds()) - 10):
                if n := await accounts.retry_links(db):
                    print(f"[Checkout] linked {n} payout account(s) Squad had refused before", flush=True)
        except Exception as e:
            print(f"[Checkout] payout link retry failed: {e}", flush=True)
        if not getattr(settings, "CHOWDECK_API_KEY", ""):
            continue
        try:
            relay, db = default_client(), get_db()
            if await lease(db, "tracker:poll", POLL_SECONDS - 10):
                await poll_active(db, relay)
            if await lease(db, "tracker:auto-book", CHECK_SECONDS - 2):
                from .auto import sweep
                if booked := (await sweep(db, relay)).get("booked"):
                    print(f"[Delivery] booked {booked} rider(s) by themselves", flush=True)
            if await lease(db, "tracker:wallet", POLL_SECONDS * WALLET_CHECK_EVERY - 10):
                ngn = getattr(settings, "DELIVERY_WALLET_ALERT_NGN", None) or DEFAULT_WALLET_ALERT_NGN
                await check_wallet(relay, int(ngn) * 100, alert)
        except Exception as e:
            print(f"[Delivery] tracker pass failed: {e}", flush=True)
