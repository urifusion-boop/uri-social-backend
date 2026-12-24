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
    ACTIVE, BOOKING, CANCELLABLE, CANCELLED, FAILED, IN_TRANSIT, JOBS, LOCKS, PREPARING, REJECTED, SETTINGS, SUCCESS, TERMINAL,
    DeliveryError,
)

DEFAULT_MARGIN_PCT = 10
DEFAULT_ITEM_TYPE = "Package"


# ── settings and price ───────────────────────────────────────────────────────

def margin_pct() -> float:
    from app.core.config import settings
    value = getattr(settings, "DELIVERY_MARGIN_PCT", DEFAULT_MARGIN_PCT)
    return DEFAULT_MARGIN_PCT if value is None else value


def customer_price(chowdeck_amount: int, pct: float) -> int:
    """What the business pays: Chowdeck's price plus Uri's margin, rounded up to a whole naira (kobo out)."""
    exact = Fraction(chowdeck_amount) * (100 + Fraction(str(pct))) / 100
    return ceil(exact / 100) * 100


async def get_settings(db, business_id: str) -> dict:
    from .auto import DEFAULT_PACKING
    doc = await db[SETTINGS].find_one({"_id": business_id}) or {"_id": business_id, "enabled": False}
    return {"auto_book": True, "packing_minutes": DEFAULT_PACKING, **doc}


async def save_settings(db, business_id: str, body: dict) -> dict:
    enabled = body.get("enabled") is True
    address = str(body.get("pickup_address") or "").strip()[:300]
    name = str(body.get("pickup_name") or "").strip()[:120]
    phone = str(body.get("pickup_phone") or "").strip()
    if enabled and not (address and name and phone):
        raise DeliveryError("Add the pickup address, a contact name and a phone number to turn delivery on.", 400, "incomplete")
    from .auto import clean_packing
    had = await get_settings(db, business_id)
    if "auto_book" in body and not isinstance(body["auto_book"], bool):
        raise DeliveryError("auto_book must be true or false.", 400, "bad_auto_book")
    doc = {"enabled": enabled, "pickup_address": address, "pickup_name": name,
           "pickup_phone": local_phone(phone) if phone else "",
           "item_type": str(body.get("item_type") or DEFAULT_ITEM_TYPE).strip()[:60], "updated_at": utcnow(),
           # Riders booked by themselves once an order is paid (on unless the shop turns it off), after this packing time.
           "auto_book": body.get("auto_book", had["auto_book"]),
           "packing_minutes": clean_packing(body["packing_minutes"]) if "packing_minutes" in body else had["packing_minutes"]}
    await db[SETTINGS].update_one({"_id": business_id}, {"$set": doc}, upsert=True)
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
    return {"price": customer_price(q["amount"], margin_pct()), "currency": "NGN", "chowdeck_amount": q["amount"],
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
    price = customer_price(q["amount"], margin_pct())
    job = {"_id": uuid.uuid4().hex, "business_id": business_id, "order_id": order_id, "provider": "chowdeck",
           "status": BOOKING, "price": price, "chowdeck_amount": q["amount"], "fee_id": q["fee_id"],
           "pickup_address": s["pickup_address"], "dropoff_address": address, "created_by": actor,
           "created_at": utcnow(), "updated_at": utcnow()}
    try:
        await db[LOCKS].insert_one({"_id": order_id, "job_id": job["_id"], "business_id": business_id, "created_at": utcnow()})
    except DuplicateKeyError:
        raise DeliveryError("A rider is already booked for this order.", 409, "already_booked")
    await db[JOBS].insert_one(job)

    try:
        await balance.debit(db, business_id, price, "charge", f"charge:{job['_id']}", order_id)
    except DeliveryError as e:
        await _end(db, job, {"status": FAILED, "failure": e.reason})
        raise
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
        await balance.credit(db, business_id, price, "refund", f"refund:{job['_id']}", order_id)
        await _end(db, job, {"status": FAILED, "failure": str(e)[:300], "refunded": price})
        raise DeliveryError(f"Chowdeck couldn't book a rider: {e}. You haven't been charged.", 502, "chowdeck_failed") from e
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
        "delivery_pin": pin_shown, "charged": price, "booked_at": utcnow(), "updated_at": utcnow()}})
    await db[ORDERS].update_one({"_id": order_id}, {"$set": {
        "delivery.provider": "chowdeck", "delivery.job_id": job["_id"], "delivery.tracking_url": made.get("tracking_url", ""),
        "delivery.pin": pin_shown}})
    order = await orders.get_order(db, business_id, order_id)
    await orders._log(db, order, "delivery_booked", actor, {"job_id": job["_id"], "tracking_url": made.get("tracking_url", ""),
                                                            "pin": pin_shown, "price": price}, f"delivery_booked:{job['_id']}")
    return await db[JOBS].find_one({"_id": job["_id"]})


# ── tracking ─────────────────────────────────────────────────────────────────

async def refresh(db, job: dict, relay) -> dict:
    """Ask Chowdeck where the rider is and move the order along when that changed."""
    if job["status"] in TERMINAL or job.get("cancelling") or not job.get("chowdeck_reference"):
        return job
    fresh = await relay.get(job["chowdeck_reference"])
    status = fresh.get("status") or job["status"]
    if status == job["status"]:
        return job
    fields = {"status": status, "tracking_url": fresh.get("tracking_url") or job.get("tracking_url", ""),
              "driver": fresh.get("driver") or job.get("driver") or {}}
    if not await _move(db, job, fields):
        return await db[JOBS].find_one({"_id": job["_id"]})        # it moved on meanwhile (a cancel): leave it
    job = await db[JOBS].find_one({"_id": job["_id"]})
    order = await db[ORDERS].find_one({"_id": job["order_id"], "business_id": job["business_id"]})
    if not order:
        return job
    biz, oid = job["business_id"], job["order_id"]
    if status == IN_TRANSIT and order["status"] in OPEN:
        track = job.get("tracking_url", "")
        await _step(db, biz, oid, ON_THE_WAY, f"Track it here: {track}" if track else "")
    elif status == SUCCESS and order["status"] in OPEN:
        if order["payment_status"] == PAID:
            await _step(db, biz, oid, FULFILLED)
        else:
            await orders._log(db, order, "delivery_status", "chowdeck", {"job_id": job["_id"], "status": status, "unpaid": True})
    elif status == REJECTED:
        # Whether Chowdeck refunds Uri for a rejected delivery isn't documented yet: the team decides the refund.
        await db[JOBS].update_one({"_id": job["_id"]}, {"$set": {"needs_review": True}})
        if order["status"] in OPEN:
            await _step(db, biz, oid, DELIVERY_FAILED)
    return await db[JOBS].find_one({"_id": job["_id"]})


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
    charged = int(job.get("charged") or 0)
    if charged:
        await balance.credit(db, business_id, charged, "refund", f"refund:{job['_id']}", order_id)
    job = await _end(db, job, {"status": CANCELLED, "cancel_reason": reason[:300], "cancelled_by": actor, "refunded": charged})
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

    while True:
        await asyncio.sleep(POLL_SECONDS)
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
            if await lease(db, "tracker:auto-book", POLL_SECONDS - 10):
                from .auto import sweep
                if booked := (await sweep(db, relay)).get("booked"):
                    print(f"[Delivery] booked {booked} rider(s) by themselves", flush=True)
            if await lease(db, "tracker:wallet", POLL_SECONDS * WALLET_CHECK_EVERY - 10):
                ngn = getattr(settings, "DELIVERY_WALLET_ALERT_NGN", None) or DEFAULT_WALLET_ALERT_NGN
                await check_wallet(relay, int(ngn) * 100, alert)
        except Exception as e:
            print(f"[Delivery] tracker pass failed: {e}", flush=True)
