"""Each business's prepaid delivery balance, in kobo, with a ledger row for every movement.

A ledger row's _id is "<business>:<reference>", so the same top-up, charge or refund can never land twice,
however many times a webhook or a retry repeats it. A charge only goes through if the balance covers it."""
from __future__ import annotations

from typing import Optional

from pymongo.errors import DuplicateKeyError

from app.agents.catalog.models import utcnow

from .models import BALANCES, LEDGER, DeliveryError

KINDS = ("topup", "charge", "refund", "adjustment")


async def get(db, business_id: str) -> int:
    doc = await db[BALANCES].find_one({"_id": business_id})
    return int((doc or {}).get("balance") or 0)


async def _claim(db, business_id: str, amount: int, kind: str, reference: str, order_id: Optional[str]) -> bool:
    if kind not in KINDS:
        raise ValueError(f"unknown ledger kind {kind}")
    try:
        await db[LEDGER].insert_one({"_id": f"{business_id}:{reference}", "business_id": business_id, "kind": kind,
                                     "amount": amount, "reference": reference, "order_id": order_id, "applied": False,
                                     "created_at": utcnow()})
        return True
    except DuplicateKeyError:
        return False


async def _applied(db, business_id: str, reference: str) -> int:
    now = await get(db, business_id)
    await db[LEDGER].update_one({"_id": f"{business_id}:{reference}"}, {"$set": {"applied": True, "balance_after": now}})
    return now


async def credit(db, business_id: str, amount: int, kind: str, reference: str, order_id: Optional[str] = None) -> int:
    if amount <= 0:
        raise ValueError("credit must be positive")
    if not await _claim(db, business_id, amount, kind, reference, order_id):
        return await get(db, business_id)
    await db[BALANCES].update_one({"_id": business_id}, {"$inc": {"balance": amount}, "$set": {"updated_at": utcnow()}},
                                  upsert=True)
    now = await _applied(db, business_id, reference)
    if kind in ("topup", "adjustment"):
        try:
            from .auto import balance_added
            await balance_added(db, business_id)
        except Exception as e:                  # the half-hourly look still books it
            print(f"[Delivery] riders waiting on {business_id}'s balance not re-checked: {type(e).__name__}: {e}", flush=True)
    return now


async def debit(db, business_id: str, amount: int, kind: str, reference: str, order_id: Optional[str] = None) -> int:
    if amount <= 0:
        raise ValueError("debit must be positive")
    if not await _claim(db, business_id, -amount, kind, reference, order_id):
        return await get(db, business_id)
    taken = await db[BALANCES].update_one({"_id": business_id, "balance": {"$gte": amount}},
                                          {"$inc": {"balance": -amount}, "$set": {"updated_at": utcnow()}})
    if not taken.modified_count:
        await db[LEDGER].delete_one({"_id": f"{business_id}:{reference}", "applied": False})
        raise DeliveryError("Your delivery balance is too low for this delivery. Top up and try again.", 402, "low_balance",
                            needed=amount, balance=await get(db, business_id))
    return await _applied(db, business_id, reference)


async def history(db, business_id: str, limit: int = 50) -> list[dict]:
    return await db[LEDGER].find({"business_id": business_id, "applied": True}).sort("created_at", -1).to_list(limit)
