"""What each business owes Uri: 2% of its sales, less whatever a payment company already kept for us.

`uri_fees` is a ledger with one line per sale and one per payment, and the balance is their sum. A sale's line is
always worked out again from the order, so a repeat, a refund or a retry corrects it instead of adding to it. How a
customer paid makes no difference here: a payment company that splits the money only sets `online.fee_taken`.

`uri_fee_accounts` keeps each business's sum, so the order page reads one small record however many sales there are."""
from __future__ import annotations

import os
import re
import secrets
from datetime import datetime, timedelta
from typing import Any, Optional

from pymongo import ReturnDocument

from app.agents.catalog.models import iso, utcnow
from app.agents.orders.models import CANCELLED, EXPIRED, ORDERS, PAID, PAYMENTS, OrderError
from app.core.config import settings

from .payments import accounts
from .payments.base import ANY, FAILED, Ask, PaymentError
from .payments.fee import uri_fee

LEDGER, ACCOUNTS, PAYINS = "uri_fees", "uri_fee_accounts", "uri_fee_payments"
LIMIT = 1_000_000                               # kobo owed at which direct transfer pauses
AFTER = timedelta(days=30)                      # or once a fee is this old
LEAST = 10_000                                  # too little to be worth a payment, or a pause
CURRENCY = "NGN"
MINUTES, SPARE, GIVE_UP = 30, timedelta(minutes=10), timedelta(hours=24)
LOOK_AGAIN = timedelta(seconds=4)
PAGE = 20
TRIGGERS = ("payment_status_changed", "payment_after_cancel", "paid_late", "refund_status_changed", "adjusted", "cancelled")
_OURS = re.compile(r"^URIFEE-[0-9a-f]{16}$")


def _staging() -> bool:
    return os.getenv("APP_ENV", "").lower() in ("development", "dev")


def since() -> Optional[datetime]:
    """Sales confirmed from this day carry the fee; None while it isn't charged here. Nothing older is ever billed."""
    day = (settings.URI_FEES_FROM or "").strip() or ("2026-12-21" if _staging() else "2026-12-28")
    try:
        return datetime.strptime(day, "%Y-%m-%d") if day else None
    except ValueError:
        print(f"[Fees] URI_FEES_FROM isn't a date: {day!r}", flush=True)
        return None


# ── what a sale owes ─────────────────────────────────────────────────────────

def _counts(order: dict) -> bool:
    """Sales Uri brought in: from a chat, or through the checkout page. One the shop only typed in for its records is free."""
    start, at = since(), order.get("confirmed_at")
    return bool(start and at and not order.get("test") and at.replace(tzinfo=None) >= start and order["currency"] == CURRENCY
                and (order.get("source") == "onebox" or order.get("details_at")))


def on_sale(order: dict) -> int:
    if not _counts(order) or order["status"] in (CANCELLED, EXPIRED):
        return 0
    return uri_fee(order, order["paid_amount"])


async def sync(db, business_id: str, order_id: str) -> None:
    """Makes the ledger agree with the order as it stands now."""
    order = await db[ORDERS].find_one({"_id": order_id, "business_id": business_id})
    if not order or not _counts(order):
        return
    taken = sum((p.get("online") or {}).get("fee_taken", 0) for p in
                await db[PAYMENTS].find({"order_id": order_id, "status": PAID, "online.fee_taken": {"$gt": 0}}).to_list(100))
    fee = on_sale(order)
    owed, now = fee - taken, utcnow()
    line = {"amount": owed, "fee": fee, "taken": taken, "sale": order["paid_amount"] - order.get("refunded_amount", 0), "updated_at": now}
    old = await db[LEDGER].find_one({"_id": f"sale:{order_id}"}, {"_id": 1})
    if not old and not fee and not taken:
        return
    await db[LEDGER].update_one({"_id": f"sale:{order_id}"}, {"$set": line, "$setOnInsert": {
        "business_id": business_id, "kind": "sale", "order_id": order_id, "order_number": order["order_number"], "at": now}}, upsert=True)
    await _recount(db, business_id)


async def heard_event(row: dict) -> None:
    """The outbox's copy of an order change: it catches anything missed the first time, and is retried until it works."""
    kind, order_id = str(row.get("type") or ""), (row.get("payload") or {}).get("order_id")
    if order_id and kind.removeprefix("order.") in TRIGGERS:
        from app.core.primary_db import primary
        from app.database import get_db
        await sync(primary(get_db()), row["business_id"], order_id)


# ── the balance ──────────────────────────────────────────────────────────────

async def _due_since(db, business_id: str, balance: int) -> Optional[datetime]:
    """Payments clear the oldest sales first, so what is owed belongs to the newest ones."""
    if balance <= 0:
        return None
    left, at = balance, None
    async for line in db[LEDGER].find({"business_id": business_id, "kind": "sale", "amount": {"$gt": 0}}).sort("at", -1):
        left, at = left - line["amount"], line["at"]
        if left <= 0:
            break
    return at


async def _recount(db, business_id: str) -> None:
    """Saved only if nothing was written while adding up, so the last writer always leaves the right sum."""
    await db[ACCOUNTS].update_one({"_id": business_id}, {"$inc": {"v": 1}}, upsert=True)
    for _ in range(8):
        v = (await db[ACCOUNTS].find_one({"_id": business_id}))["v"]
        rows = await db[LEDGER].aggregate([{"$match": {"business_id": business_id}}, {"$group": {"_id": None, "sum": {"$sum": "$amount"}}}]).to_list(1)
        balance = rows[0]["sum"] if rows else 0
        res = await db[ACCOUNTS].update_one({"_id": business_id, "v": v}, {"$set": {
            "balance": balance, "due_since": await _due_since(db, business_id, balance), "updated_at": utcnow()}})
        if res.matched_count:
            return
    raise RuntimeError(f"fees for {business_id} kept changing")     # the outbox tries again


def _paused(account: dict, now: datetime) -> bool:
    balance, at = account.get("balance", 0), account.get("due_since")
    return balance >= LIMIT or bool(balance >= LEAST and at and at.replace(tzinfo=None) <= (now - AFTER).replace(tzinfo=None))


async def direct_allowed(db, business_id: str) -> bool:
    """May customers be shown the shop's own ways to be paid? The one place that decides it, for the order page and Jane."""
    return settings.CHECKOUT_DIRECT_TRANSFER and not await behind(db, business_id)


async def behind(db, business_id: str) -> bool:
    """Owes too much, or for too long. Money that reaches the shop without passing a payment company waits until it's paid."""
    return since() is not None and _paused(await db[ACCOUNTS].find_one({"_id": business_id}) or {}, utcnow())


async def statement(db, business_id: str, can_pay: bool, before: str = "") -> dict:
    start = since()
    if start is None:
        return {"available": False}
    await refresh(db, business_id)
    a, now = await db[ACCOUNTS].find_one({"_id": business_id}) or {}, utcnow()
    last = await db[LEDGER].find_one({"_id": before, "business_id": business_id}) if before else None
    older = {"$or": [{"at": {"$lt": last["at"]}}, {"at": last["at"], "_id": {"$lt": last["_id"]}}]} if last else {}
    rows = await db[LEDGER].find({"business_id": business_id, **older}).sort([("at", -1), ("_id", -1)]).to_list(PAGE + 1)
    company = await accounts.provider()
    balance, at = a.get("balance", 0), a.get("due_since")
    return {"available": True, "balance": balance, "limit": LIMIT, "days": AFTER.days, "paused": _paused(a, now),
            "direct": settings.CHECKOUT_DIRECT_TRANSFER, "pause_at": iso(at + AFTER) if at and balance >= LEAST else None,
            "can_pay": can_pay and balance >= LEAST and company is not None, "can_edit": can_pay, "test": bool(company and company.test),
            "lines": [{"id": r["_id"], "kind": r["kind"], "order_number": r.get("order_number", ""), "sale": r.get("sale", 0), "fee": r.get("fee", 0),
                       "taken": r.get("taken", 0), "amount": r["amount"], "at": iso(r["at"])} for r in rows[:PAGE]],
            "next": rows[PAGE - 1]["_id"] if len(rows) > PAGE else None}


# ── paying it ────────────────────────────────────────────────────────────────

async def pay(db, business_id: str, actor: str) -> str:
    """The payment page for everything owed. The money comes to Uri's own account."""
    from .payments.flow import RECEIPTS
    from .payments.squad import expired
    if since() is None:
        raise OrderError("There are no fees here.", 404)
    await refresh(db, business_id)
    balance, now = (await db[ACCOUNTS].find_one({"_id": business_id}) or {}).get("balance", 0), utcnow()
    if balance < LEAST:
        raise OrderError("There's nothing to pay right now.", 409, "nothing_due")
    company = await accounts.provider()
    if company is None:
        raise OrderError("Paying online isn't set up here yet.", 409, "not_online")
    mine = {"business_id": business_id, "online.state": "open", "amount": balance}
    live = await db[PAYINS].find_one(mine, sort=[("created_at", -1)])
    if live and live["online"].get("url") and not expired(live["online"]["expires_at"], now + timedelta(minutes=2)):
        return live["online"]["url"]
    ref = f"URIFEE-{secrets.token_hex(8)}"
    web = (settings.WEB_APP_URL or "").strip("'\" ").rstrip("/")
    row = {"_id": ref, "reference": ref, "business_id": business_id, "amount": balance, "currency": CURRENCY, "by": actor, "created_at": now,
           "online": {"provider": company.name, "test": company.test, "state": "open", "expires_at": now + timedelta(minutes=MINUTES),
                      "checked_at": now, "next_check_at": now + timedelta(minutes=1)}}
    await db[PAYINS].insert_one(row)
    try:
        offer = await company.start(Ask(ref, balance, CURRENCY, ANY, RECEIPTS, return_url=f"{web}/workspace" if web else "", minutes=MINUTES))
    except PaymentError as e:
        print(f"[Fees] {company.name} could not start {ref}: {e}", flush=True)
        await _close(db, ref, "unavailable")
        raise OrderError("The payment page isn't working right now. Try again in a moment.", 502, "provider")
    await db[PAYINS].update_one({"_id": ref}, {"$set": {"online.url": offer.url}})
    return offer.url


async def _close(db, ref: str, state: str) -> None:
    await db[PAYINS].update_one({"_id": ref}, {"$set": {"online.state": state}, "$unset": {"online.next_check_at": ""}})


async def _check(db, payin: dict) -> None:
    """Asks the payment company, one worker at a time. Only its answer clears a balance."""
    now = utcnow()
    age = now.replace(tzinfo=None) - payin["created_at"].replace(tzinfo=None)
    mine = await db[PAYINS].find_one_and_update(
        {"_id": payin["_id"], "online.state": "open", "online.checked_at": {"$lte": now - LOOK_AGAIN}},
        {"$set": {"online.checked_at": now, "online.next_check_at": now + timedelta(minutes=1 if age < timedelta(hours=1) else 30)}},
        return_document=ReturnDocument.AFTER)
    company = await accounts.provider() if mine else None
    if not mine or company is None or company.name != mine["online"]["provider"]:
        return
    try:
        verdict = await company.verify(mine)
    except PaymentError as e:
        print(f"[Fees] could not check {mine['_id']}: {e}", flush=True)
        return
    if verdict.state == PAID and verdict.amount > 0 and verdict.currency == CURRENCY:
        # The line first, then the state: a crash in between writes the same line again.
        await db[LEDGER].update_one({"_id": f"payment:{mine['_id']}"}, {"$set": {"amount": -verdict.amount}, "$setOnInsert": {
            "business_id": mine["business_id"], "kind": "payment", "reference": mine["_id"], "at": now}}, upsert=True)
        await _recount(db, mine["business_id"])
        await _close(db, mine["_id"], PAID)
    elif verdict.state == FAILED or age > GIVE_UP:
        await _close(db, mine["_id"], FAILED if verdict.state == FAILED else "ended")


async def refresh(db, business_id: str) -> None:
    for p in await db[PAYINS].find({"business_id": business_id, "online.state": "open"}).sort("created_at", -1).to_list(5):
        await _check(db, p)


async def heard(db, payload: Any) -> None:
    """Squad named one of these payments. Like every webhook here it is only a nudge to ask."""
    payload = payload if isinstance(payload, dict) else {}
    body = payload.get("Body") if isinstance(payload.get("Body"), dict) else payload
    for ref in {str(src.get(k) or "") for src in (payload, body) for k in ("TransactionRef", "transaction_ref", "merchant_reference")}:
        if _OURS.match(ref) and (p := await db[PAYINS].find_one({"_id": ref})):
            await _check(db, p)


async def sweep(db) -> None:
    """Payments whose page was closed, and shops that have just reached the limit."""
    now = utcnow()
    for p in await db[PAYINS].find({"online.next_check_at": {"$lte": now}}).sort("online.next_check_at", 1).to_list(60):
        try:
            await _check(db, p)
        except Exception as e:
            print(f"[Fees] {p['_id']} not settled: {type(e).__name__}: {e}", flush=True)
    if since() is None or not settings.CHECKOUT_DIRECT_TRANSFER:
        return
    due = {"$or": [{"balance": {"$gte": LIMIT}}, {"balance": {"$gte": LEAST}, "due_since": {"$lte": now - AFTER}}]}
    for a in await db[ACCOUNTS].find({**due, "told": {"$ne": True}}).to_list(100):
        if (await db[ACCOUNTS].update_one({"_id": a["_id"], "told": {"$ne": True}}, {"$set": {"told": True}})).modified_count:
            await _tell_owner(db, a["_id"], a["balance"])
    await db[ACCOUNTS].update_many({"told": True, "$nor": due["$or"]}, {"$set": {"told": False}})


async def _tell_owner(db, business_id: str, balance: int) -> None:
    try:
        from app.agents.inbox.agent import _owner_of
        from app.services.brand_notifier import notify_in_app
        if user_id := await _owner_of(db, business_id):
            await notify_in_app(db, user_id, business_id, "uri_fees", "Pay your Uri fees to turn direct transfer back on",
                                f"You owe ₦{balance / 100:,.0f}. Until it's paid, customers don't see your own bank details. "
                                "Pay it in Business details, under Payments.", "/workspace")
    except Exception as e:                      # the page says it too
        print(f"[Fees] {business_id} not told: {type(e).__name__}: {e}", flush=True)
