"""Paying online: start an attempt, find out what happened to it, and tell the order.

Nothing the browser, the chat or a webhook says makes an order paid. They only prompt us to ask the
payment company, and its answer goes through the same orders.record_payment as every other payment."""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from pymongo import ReturnDocument

from app.agents.catalog.models import iso, utcnow
from app.agents.checkout.links import checkout_link
from app.agents.orders import service as orders
from app.agents.orders.models import OPEN, ORDERS, PAYMENTS, OrderError
from app.agents.orders.notify import _money

from . import accounts, fee
from .base import ANY, FAILED, METHODS, PAID, RETURNED, TRANSFER, Ask, PaymentError, expired

# What the customer may pick: a dedicated bank-transfer account number, or "Pay online" (ANY), which opens
# the provider's own page where card, bank/OPay/PalmPay, transfer and USSD are all offered together. Card
# isn't a button of its own — if it's live on the account it shows up inside that page, and if it isn't the
# page simply offers the other ways, so a customer is never dead-ended on a channel that can't take money.
PICKABLE = (TRANSFER, ANY)

ACTOR = "customer:checkout"
MINUTES = 30                                # how long an account number or payment page is offered for
SPARE = timedelta(minutes=10)               # the order outlives it by this much, for a slow bank
LOOK_AGAIN = timedelta(seconds=4)
# Pay pressed again on a page nobody has started paying on: a fresh page instead of the same one. Squad can kill a
# page while still calling it pending (staging 23 Dec 2026: "Invalid link" in the browser, handed back for 30 minutes).
# Not sooner than this, so a double tap is still the same payment.
FRESH_AFTER = timedelta(seconds=45)
GIVE_UP = timedelta(hours=24)
MOST_TRIES = 25
RECEIPTS = "hello@urisocial.com"            # Squad needs an email; used when the customer gave none
CURRENCY = "NGN"
_OURS = re.compile(r"^ORD-[\w-]{4,60}$")


class PayError(OrderError):
    pass


def _live(pay: dict, order: dict, now: datetime) -> bool:
    o = pay["online"]
    return o["state"] == "open" and bool(o.get("url") or o.get("account")) and pay["amount"] == order["due_amount"] \
        and not o.get("replaced_at") and not expired(o.get("expires_at"), now + timedelta(minutes=2))


async def _start_afresh(db, company, pay: dict, now: datetime) -> bool:
    """A page link the customer has come back from without paying: put it aside for a fresh one. It stays open and
    watched, so if they do pay on it after all, that payment still counts (a second one is owed back as usual)."""
    o = pay["online"]
    if o.get("account") or not o.get("url") or now.replace(tzinfo=None) - pay["created_at"].replace(tzinfo=None) < FRESH_AFTER:
        return False
    if not hasattr(company, "untouched") or not await company.untouched(pay):
        return False
    await db[PAYMENTS].update_one({"_id": pay["_id"]}, {"$set": {"online.replaced_at": now}})
    return True


async def _attempts(db, order_id: str) -> list[dict]:
    return await db[PAYMENTS].find({"order_id": order_id, "online": {"$exists": True}}).sort("created_at", -1).to_list(MOST_TRIES + 5)


async def offered(db, order: dict) -> Optional[dict]:
    """What the page shows, or None when this order can't be paid online."""
    if order["currency"] != CURRENCY:
        return None
    on = await accounts.ready(db, order["business_id"])
    if not on:
        return None
    now, tries = utcnow(), await _attempts(db, order["_id"])
    live = next((p for p in tries if p["online"].get("account") and _live(p, order, now)), None)
    last = tries[0]["online"]["state"] if tries else ""
    return {"test": on[0].test, "methods": list(PICKABLE), "last": last if last in (FAILED, RETURNED) else "",
            "waiting": any(p["online"]["state"] == "open" for p in tries),
            "test_page": bool(on[0].test and not live and any(_page_open(p, order, now) for p in tries)),
            "account": {**live["online"]["account"], "amount": live["amount"], "expires_at": iso(live["online"]["expires_at"])} if live else None}


async def start(db, order: dict, method: str, actor: str = ACTOR) -> dict:
    """The attempt to pay with: the one already open, or a new one for exactly what is still owed."""
    from app.agents.checkout.service import _awaiting_shop
    if method not in (*METHODS, ANY):
        raise PayError("Choose how to pay.")
    if order["status"] not in OPEN or order["due_amount"] <= 0:
        raise PayError("There is nothing to pay on this order.", 409, "nothing_due")
    if await _awaiting_shop(db, order):
        raise PayError("The shop has to confirm this first. Don't pay yet.", 409, "shop_first")
    on = await accounts.ready(db, order["business_id"]) if order["currency"] == CURRENCY else None
    if not on:
        raise PayError("Online payment isn't available for this order. Ask in the chat how to pay.", 409, "not_online")
    company, payout = on
    now, tries = utcnow(), await _attempts(db, order["_id"])
    for pay in tries:
        if pay["online"]["method"] == method and _live(pay, order, now):
            if await _start_afresh(db, company, pay, now):
                break
            return pay
    if len(tries) >= MOST_TRIES:
        raise PayError("Too many tries. Ask in the chat how to pay.", 429, "too_many")
    ends = now + timedelta(minutes=MINUTES)
    # With a provider that splits, Uri's cut on this payment is taken off at the bank and lands in Uri's own
    # account; `split` records how much, so the fee ledger nets it off and never bills the shop for it again.
    splits = getattr(company, "splits", False) and payout.get("payee")
    split = fee.split_for(order, order["due_amount"]) if splits else 0                     # Uri's 2% commission
    deliv = fee.delivery_split_for(order, order["due_amount"]) if splits else 0            # the delivery fee (Uri pays the rider)
    pay = await orders.request_payment(db, order["business_id"], order["_id"], None, actor, online={
        "provider": company.name, "test": company.test, "method": method, "state": "open", "expires_at": ends,
        "next_check_at": now + timedelta(minutes=1), "checked_at": now,
        **({"split": split} if split else {}), **({"delivery": deliv} if deliv else {})})
    customer = order["customer"]
    try:
        # The provider routes one amount to Uri: commission + delivery. The two are kept apart on our own
        # record (fee_taken vs delivery_taken) so the commission ledger and the shop's earnings stay right.
        offer = await company.start(Ask(pay["reference"], pay["amount"], pay["currency"], method, customer.get("email") or RECEIPTS,
                                        customer.get("name", ""), checkout_link(order), payout.get("payee", ""), split + deliv, MINUTES))
    except PaymentError as e:
        print(f"[Checkout] {company.name} could not start {pay['reference']}: {e}", flush=True)
        await db[PAYMENTS].update_one({"_id": pay["_id"]}, {"$set": {"online.state": "unavailable"}, "$unset": {"online.next_check_at": ""}})
        await orders.mark_payment_failed(db, order["business_id"], order["_id"], pay["reference"], f"provider:{company.name}")
        raise PayError("That way to pay isn't working right now. Try another one.", 502, "provider")
    ends = offer.expires_at or ends
    saved = await db[PAYMENTS].find_one_and_update(
        {"_id": pay["_id"]}, {"$set": {"online.url": offer.url, "online.account": offer.account, "online.expires_at": ends}},
        return_document=ReturnDocument.AFTER)
    await db[ORDERS].update_one({"_id": order["_id"], "payment_due_at": {"$lt": ends + SPARE}}, {"$set": {"payment_due_at": ends + SPARE}})
    return saved


# ── finding out ──────────────────────────────────────────────────────────────

async def check(db, pay: dict) -> str:
    """Asks the payment company once, one worker at a time, and passes on what it says."""
    now = utcnow()
    age = now.replace(tzinfo=None) - pay["created_at"].replace(tzinfo=None)
    later = now + (timedelta(minutes=1) if age < timedelta(hours=1) else timedelta(minutes=30))
    mine = await db[PAYMENTS].find_one_and_update(
        {"_id": pay["_id"], "online.state": {"$ne": PAID}, "online.checked_at": {"$lte": now - LOOK_AGAIN}},
        {"$set": {"online.checked_at": now, "online.next_check_at": later}}, return_document=ReturnDocument.AFTER)
    if not mine:
        return pay["online"]["state"]
    company = await accounts.provider()
    if company is None or company.name != mine["online"]["provider"]:
        return mine["online"]["state"]
    try:
        verdict = await company.verify(mine)
    except PaymentError as e:
        print(f"[Checkout] could not check {mine['reference']}: {e}", flush=True)
        return mine["online"]["state"]
    actor = f"provider:{company.name}"
    if verdict.state == PAID:
        after = await orders.record_payment(db, mine["business_id"], mine["order_id"], verdict.amount, "provider", actor, reference=mine["reference"],
                                            transaction_id=f"{company.name}:{mine['reference']}", method=mine["online"]["method"],
                                            currency=verdict.currency)
        scope = f"{mine['business_id']}:{company.name}:{mine['reference']}"
        if verdict.split is not None:
            # A splitting provider already sent this much of the payment to Uri's own account: the 2% commission
            # plus the delivery fee. We split it back into its two parts from what we asked for, so the Uri fee
            # ledger reads only the commission (fee_taken) and the shop's earnings exclude delivery (delivery_taken).
            requested_split = max(0, mine["online"].get("split", 0))
            requested_deliv = max(0, mine["online"].get("delivery", 0))
            moved = max(0, verdict.split)
            commission = min(requested_split, moved)                 # commission first; delivery is the remainder
            await db[PAYMENTS].update_one({"txn_scope": scope}, {"$set": {
                "online.fee_taken": commission,
                "online.delivery_taken": min(requested_deliv, moved - commission)}})
        if verdict.fee is not None:
            # On the line that holds the money, which is the attempt itself unless that was already used
            await db[PAYMENTS].update_one({"txn_scope": scope}, {"$set": {"provider_fee": verdict.fee}})
        if await _close(db, mine, PAID):
            await _tell(db, after, verdict.amount, mine["online"]["test"])
    elif verdict.state == FAILED:
        if await _close(db, mine, FAILED):
            await orders.mark_payment_failed(db, mine["business_id"], mine["order_id"], mine["reference"], actor)
    elif verdict.state == RETURNED:
        await _close(db, mine, RETURNED)
    elif age > GIVE_UP:
        await _close(db, mine, "ended")
    return verdict.state


async def _close(db, pay: dict, state: str) -> bool:
    """True for the one worker that moved it. Its saved payment may already be this row or a new one beside it."""
    res = await db[PAYMENTS].update_one({"_id": pay["_id"], "online.state": {"$nin": [PAID, state]}},
                                        {"$set": {"online.state": state}, "$unset": {"online.next_check_at": ""}})
    return res.modified_count == 1


async def _tell(db, after: dict, amount: int, test: bool) -> None:
    from app.agents.checkout.service import _tell_team
    n, got = after["order_number"], _money(amount, after["currency"])
    lp = after.get("late_payment") or {}
    late = lp.get("outcome") if lp.get("amount") == amount and lp.get("at") and utcnow() - lp["at"].replace(tzinfo=None) < timedelta(hours=1) else ""
    name = (after.get("customer") or {}).get("name") or "The customer"
    gone = next((ln["snapshot"]["name"] for ln in after["lines"] if ln.get("late_unavailable")), "an item")
    if late == "reopened":
        text = f"{name} paid {got} after the time to pay ran out. Everything was still in stock, so the order is back on. You can prepare it."
    elif late == "sold_out":
        text = (f"{name} paid {got} after the time to pay ran out, and {gone} has sold out since. We've told them their money is coming back. "
                "Request the refund on the order, or offer something similar in the chat.")
    elif after["status"] not in OPEN and after["status"] != "completed":
        text = f"{got} arrived after the order was closed. Request the refund on the order."
    elif after["due_amount"] > 0:
        text = f"{got} received. {_money(after['due_amount'], after['currency'])} is still due."
    elif after.get("overpaid_amount"):
        text = f"{got} received, which is more than was owed. Request the refund of the extra on the order."
    else:
        text = f"{got} received and confirmed. You can prepare the order."
    await _tell_team(db, after, f"{'Test payment' if test else 'Payment'} for {n}", text)


async def refresh(db, order: dict) -> dict:
    """The page is open and waiting: look at this order's open attempts now."""
    open_ = [p for p in await _attempts(db, order["_id"]) if p["online"]["state"] == "open"][:4]
    if not open_:
        return order
    await asyncio.gather(*(check(db, p) for p in open_), return_exceptions=True)
    return await orders.get_order(db, order["business_id"], order["_id"])


async def heard(db, payload: Any) -> bool:
    """A webhook named one of our payments. It is only a nudge: what it claims is never used."""
    payload = payload if isinstance(payload, dict) else {}
    body = payload.get("Body") if isinstance(payload.get("Body"), dict) else payload
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}      # Paystack's shape
    named = {str(src.get(k) or "") for src in (payload, body, data)
             for k in ("TransactionRef", "transaction_ref", "transaction_reference", "merchant_reference", "reference")}
    refs = [r for r in named if _OURS.match(r)]
    if not refs:
        return False
    pay = await db[PAYMENTS].find_one({"reference": {"$in": refs}, "online": {"$exists": True}})
    if pay:
        await check(db, pay)
    return pay is not None


async def sweep(db) -> int:
    """Payments nobody is watching: the customer closed the page and no webhook came."""
    due = await db[PAYMENTS].find({"online.next_check_at": {"$lte": utcnow()}, "online.state": "open"}).sort("online.next_check_at", 1).to_list(60)
    paid = 0
    for i in range(0, len(due), 6):
        done = await asyncio.gather(*(check(db, p) for p in due[i:i + 6]), return_exceptions=True)
        for pay, result in zip(due[i:i + 6], done):
            if isinstance(result, Exception):
                print(f"[Checkout] {pay['reference']} not settled: {type(result).__name__}: {result}", flush=True)
            paid += result == PAID
    return paid


async def pretend(db, order: dict, account_number: str = "") -> None:
    """Testers have no bank app for test money: pay the open account number for them. Test mode only, and only
    for a provider that gives a transfer account (Squad). Our own account number first; else the one the payment
    page showed (pasted by the tester), since that page gives out its numbers in the browser only."""
    on = await accounts.ready(db, order["business_id"])
    now = utcnow()
    tries = await _attempts(db, order["_id"]) if on and on[0].test else []
    own = next((p for p in tries if p["online"].get("account") and _live(p, order, now)), None)
    page = next((p for p in tries if _page_open(p, order, now)), None)
    number = re.sub(r"\D", "", account_number or "")
    if not own and not (page and len(number) == 10):
        raise PayError("Paste the 10-digit account number the payment page showed you." if page else "There is no test transfer to pay.",
                       400 if page else 409, "account_number" if page else "nothing_due")
    try:
        if own:
            await on[0].pretend(own["online"]["account"]["account_number"], own["amount"])
        else:
            await on[0].pretend(number, page["amount"], page=True)
    except PaymentError as e:
        print(f"[Checkout] test transfer failed: {e}", flush=True)
        raise PayError("The test bank didn't take that number. Check it matches the payment page and that the page hasn't run out." if not own
                       else "The test bank didn't answer. Try again.", 502, "provider")


def _page_open(pay: dict, order: dict, now: datetime) -> bool:
    """A Squad page still waiting for money, set aside for a fresh one or not: the tester may be paying on either."""
    o = pay["online"]
    return o["state"] == "open" and bool(o.get("url")) and not o.get("account") and pay["amount"] == order["due_amount"] \
        and not expired(o.get("expires_at"), now)


# ── in the chat ──────────────────────────────────────────────────────────────

async def chat_details(db, order: dict) -> str:
    """The account number for this order, ready to go under Jane's message. Empty when there is none to
    give; the order's link still offers every way to pay."""
    try:
        pay = await start(db, order, TRANSFER, "jane")
    except OrderError:
        return ""
    except Exception as e:                        # never costs the customer their reply
        print(f"[Checkout] no account number for {order['order_number']}: {type(e).__name__}: {e}", flush=True)
        return ""
    a = pay["online"].get("account") or {}
    if not a:
        return ""
    until = pay["online"]["expires_at"].replace(tzinfo=timezone.utc).astimezone(timezone(timedelta(hours=1)))
    lines = [f"Transfer exactly {_money(pay['amount'], pay['currency'])} to:", a["account_number"], a["bank_name"], a["account_name"],
             f"Use it before {until.strftime('%I:%M %p').lstrip('0')}. It works once, for this order only."]
    if pay["online"]["test"]:
        lines.insert(0, "TEST PAYMENT. Please don't send real money.")
    return "\n".join(x for x in lines if x)
