"""Money that arrives after an order closed.

An order that ran out of time (nobody cancelled it) and is then paid in full goes ahead if everything can still be
held: the customer paid for it, so that is what they want. If something has sold out since, the order stays closed,
is flagged for a refund, and the customer is told. An order someone cancelled, or a payment that doesn't cover it,
only owes the money back, as before. Either way the event `paid_late` says which, for the team and the customer."""
from __future__ import annotations

from pymongo import ReturnDocument

from app.agents.catalog.models import utcnow

from .models import CONFIRMED, EXPIRED, ORDERS, QUEUED, OrderError

REOPENED, SOLD_OUT, CLOSED = "reopened", "sold_out", "closed"
FLAG = "paid_late_sold_out"


async def handle(db, order: dict, amount: int, actor: str) -> str:
    from . import service
    lapsed = order["status"] == EXPIRED and order.get("cancel_requested_by") == "system"
    if not lapsed or order["paid_amount"] < order["total"] or order.get("test"):
        outcome = CLOSED
    else:
        outcome = await _reopen(db, order, actor)
    order = await service.get_order(db, order["business_id"], order["_id"])
    gone = next((ln["snapshot"]["name"] for ln in order["lines"] if ln.get("late_unavailable")), "")
    await db[ORDERS].update_one({"_id": order["_id"]}, {"$set": {"late_payment": {"outcome": outcome, "amount": amount, "at": utcnow()}}})
    await service._log(db, order, "paid_late", actor, {"outcome": outcome, "amount": amount, "item": gone},
                       f"paid_late:{order['_id']}:{order['paid_amount']}")
    return outcome


async def _reopen(db, order: dict, actor: str) -> str:
    from . import service
    claimed = await db[ORDERS].find_one_and_update({"_id": order["_id"], "status": EXPIRED}, {"$set": {"status": "reopening"}},
                                                   return_document=ReturnDocument.AFTER)
    if not claimed:
        return CLOSED
    try:
        made = await service._reserve_all(db, claimed, actor, key=f"late:{utcnow().timestamp():.0f}")
    except Exception as e:
        if not isinstance(e, OrderError):            # never leave it half-way: closed, owed back, and tried again by nobody
            await db[ORDERS].update_one({"_id": order["_id"]}, {"$set": {"status": EXPIRED}})
            raise
        lines = claimed["lines"]
        for ln in lines:
            ln["late_unavailable"] = ln["id"] == e.extra.get("line_id")
        flags = [f for f in claimed.get("exception_flags") or [] if f.get("reason") != FLAG] + [{"line_id": "", "reason": FLAG}]
        await db[ORDERS].update_one({"_id": order["_id"]}, {"$set": {"status": EXPIRED, "lines": lines, "exception_flags": flags,
                                                                     "refund_due": True}})
        return SOLD_OUT
    lines = claimed["lines"]
    for ln, res in zip(lines, made):
        ln["reservation_id"], ln["fulfilment_status"] = res["_id"], QUEUED
    now = utcnow()
    await db[ORDERS].update_one({"_id": order["_id"]}, {
        "$set": {"status": CONFIRMED, "lines": lines, "fulfilment_status": QUEUED, "payment_due_at": None, "refund_due": False,
                 "reopened_at": now, "updated_at": now},
        "$unset": {"cancelled_at": "", "cancel_reason": "", "cancelled_by": "", "cancel_requested_by": ""}})
    again = await service._recompute_payment(db, await service.get_order(db, order["business_id"], order["_id"]), actor)
    await service._commit_if_paid(db, again, actor)
    return REOPENED

