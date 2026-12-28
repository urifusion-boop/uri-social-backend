"""The customer, not the shop, says the order arrived.

When the shop marks an order delivered (its own rider, or a pickup), the order waits for the customer: "I've received
it" completes it, "I haven't received it" opens a case for the shop. A customer who says nothing gets one reminder
after a day, and the order is taken as received after 3 days, so it never stays open for ever. A Chowdeck rider can
only finish a delivery with the code the customer was sent, so that delivery counts as confirmed by the customer.

`order.receipt`: {state: waiting | confirmed | disputed, asked_at, reminded_at, by: customer | chat | code | auto,
at, note, disputed_at}."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from pymongo import ReturnDocument

from app.agents.catalog.models import utcnow

from . import progress
from .models import COMPLETED, FULFILLED, IN_PROGRESS, ORDERS, PAID, OrderError

FIELD = "receipt"
WAITING, CONFIRMED, DISPUTED = "waiting", "confirmed", "disputed"
REMIND_AFTER = timedelta(hours=24)
AUTO_AFTER = timedelta(days=3)
BY_CUSTOMER, BY_CHAT, BY_CODE, BY_AUTO = "customer", "chat", "code", "auto"
CHOWDECK = "chowdeck"
BATCH = 200
GOT, NOT_GOT = "got", "notgot"          # the reply buttons under the message: uri:got:<order id>


def asks_customer(order: dict, actor: str) -> bool:
    """Goods the shop handed over itself. A service needs no "I got it", and Chowdeck's code already proved it."""
    return progress.way(order) in ("delivery", "pickup") and actor != CHOWDECK


def view(order: dict) -> Optional[dict]:
    """For the order page and the dashboard: where the confirmation stands, and when it confirms by itself."""
    r = order.get(FIELD)
    if not r:
        return None
    from app.agents.checkout.service import iso
    return {"state": r["state"], "by": r.get("by", ""), "note": r.get("note", ""),
            "asked_at": iso(r["asked_at"]) if r.get("asked_at") else None,
            "at": iso(r["at"]) if r.get("at") else None,
            "auto_at": iso(r["asked_at"] + AUTO_AFTER) if r["state"] == WAITING and r.get("asked_at") else None}


def started(now: datetime) -> dict:
    return {"state": WAITING, "asked_at": now}


def replies(order: dict) -> list[tuple[str, str]]:
    return [(f"uri:{GOT}:{order['_id']}", "I've received it"), (f"uri:{NOT_GOT}:{order['_id']}", "Not received yet")]


async def confirm(db, order: dict, by: str, actor: str) -> dict:
    """The order is complete. A second tap, or a tap on an order that is already complete, changes nothing."""
    from .service import _log, get_order
    state = (order.get(FIELD) or {}).get("state")
    if order["status"] == COMPLETED or state == CONFIRMED:
        return order
    if state not in (WAITING, DISPUTED) or order["status"] != IN_PROGRESS:
        raise OrderError("This order hasn't been marked delivered yet.", 409, "not_delivered")
    if progress.stage(order) != FULFILLED or order["payment_status"] != PAID:
        raise OrderError("This order isn't fully delivered and paid yet.", 409, "not_delivered")
    now = utcnow()
    won = await db[ORDERS].find_one_and_update(
        {"_id": order["_id"], "status": IN_PROGRESS, f"{FIELD}.state": {"$in": [WAITING, DISPUTED]}},
        {"$set": {"status": COMPLETED, "completed_at": now, "updated_at": now,
                  f"{FIELD}.state": CONFIRMED, f"{FIELD}.by": by, f"{FIELD}.at": now}},
        return_document=ReturnDocument.AFTER)
    if not won:
        return await get_order(db, order["business_id"], order["_id"])
    await _log(db, won, "receipt_confirmed", actor, {"by": by})
    await _log(db, won, "completed", actor, {}, f"completed:{won['_id']}")
    return won


async def dispute(db, order: dict, note: str, actor: str) -> dict:
    """The customer says it hasn't arrived: nothing completes, and the shop is told to sort it out."""
    from .service import _log, get_order
    r = order.get(FIELD) or {}
    if order["status"] == COMPLETED or r.get("state") == CONFIRMED:
        raise OrderError("This order was already confirmed as received. Ask in the chat if something is wrong.", 409, "confirmed")
    if r.get("state") not in (WAITING, DISPUTED):
        raise OrderError("This order hasn't been marked delivered yet.", 409, "not_delivered")
    note = " ".join(str(note or "").split())[:300]
    if r.get("state") == DISPUTED and note == r.get("note", ""):
        return order                                             # a second tap
    now = utcnow()
    await db[ORDERS].update_one({"_id": order["_id"]}, {"$set": {f"{FIELD}.state": DISPUTED, f"{FIELD}.note": note,
                                                                f"{FIELD}.disputed_at": now, "updated_at": now}})
    order = await get_order(db, order["business_id"], order["_id"])
    await _log(db, order, "receipt_disputed", actor, {"note": note}, f"disputed:{order['_id']}:{now.isoformat()}")
    from app.agents.checkout.service import _tell_team
    await _tell_team(db, order, f"{order['order_number']}: the customer says it hasn't arrived",
                     (f"\"{note}\". " if note else "") + "It was marked delivered. Check with your rider, then mark it delivered again "
                     "to ask the customer once more, or refund them.")
    await _bell(db, order, f"{order['order_number']} not received", "The customer says the order hasn't arrived. See it in Compliance.")
    return order


async def ask_again(db, order: dict, actor: str) -> dict:
    """The shop has sorted it out (delivered again, found the parcel): the customer is asked once more."""
    from .service import _log, get_order
    if (order.get(FIELD) or {}).get("state") != DISPUTED or order["status"] != IN_PROGRESS:
        raise OrderError("Only an order the customer said hasn't arrived can be asked about again.", 409, "not_disputed")
    now = utcnow()
    await db[ORDERS].update_one({"_id": order["_id"]}, {"$set": {FIELD: {**started(now), "asked_before": order[FIELD]},
                                                                "updated_at": now}})
    order = await get_order(db, order["business_id"], order["_id"])
    await _log(db, order, "receipt_asked", actor, {}, f"asked:{order['_id']}:{now.isoformat()}")
    return order


async def _bell(db, order: dict, title: str, text: str) -> None:
    try:
        from app.agents.inbox.agent import _owner_of
        from app.services.brand_notifier import notify_in_app
        if user_id := await _owner_of(db, order["business_id"]):
            await notify_in_app(db, user_id, order["business_id"], "order_receipt", title, text, "/workspace")
    except Exception as e:
        print(f"[Orders] {order['order_number']} receipt alert not sent: {type(e).__name__}: {e}", flush=True)


async def sweep(db, now: Optional[datetime] = None) -> dict:
    """One reminder after a day of silence; taken as received after 3 days. A disputed order is never auto-confirmed."""
    from .service import _log
    now, out = now or utcnow(), {"reminded": 0, "confirmed": 0}
    for order in await db[ORDERS].find({f"{FIELD}.state": WAITING, "status": IN_PROGRESS,
                                        f"{FIELD}.asked_at": {"$lte": now - AUTO_AFTER}}).limit(BATCH).to_list(BATCH):
        try:
            await confirm(db, order, BY_AUTO, "system")
            out["confirmed"] += 1
        except OrderError as e:
            print(f"[Orders] {order['order_number']} not confirmed by itself: {e.detail}", flush=True)
    for order in await db[ORDERS].find({f"{FIELD}.state": WAITING, "status": IN_PROGRESS, f"{FIELD}.reminded_at": {"$exists": False},
                                        f"{FIELD}.asked_at": {"$lte": now - REMIND_AFTER}}).limit(BATCH).to_list(BATCH):
        done = await db[ORDERS].update_one({"_id": order["_id"], f"{FIELD}.reminded_at": {"$exists": False}},
                                           {"$set": {f"{FIELD}.reminded_at": now}})
        if done.modified_count:
            await _log(db, order, "receipt_reminder", "system", {}, f"remind:{order['_id']}:{order[FIELD]['asked_at'].isoformat()}")
            out["reminded"] += 1
    return out
