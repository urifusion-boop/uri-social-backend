"""Order workflow. Prices come from the catalog, never the caller; reservations are all-or-none;
payment is only ever recorded from a verified source; the three status dimensions move independently."""
from __future__ import annotations

import secrets
import hashlib
import uuid
from datetime import datetime, timedelta
from typing import Any, Optional

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.agents.catalog import events, reservations
from app.agents.catalog.items import effective_price, get_item, list_variants
from app.agents.catalog.models import CatalogError, utcnow

from . import receipt, notify, progress
from .models import (
    AUDIT, AWAITING_CUSTOMER, CANCELLED, COMPLETED, CONFIRMED, COUNTERS, CURRENCY_MISMATCH, DEFAULT_PAYMENT_WINDOW_HOURS, DELIVERY_FAILED, DRAFT, EDITABLE,
    EXPIRED, FAILED, FULFILLED, IN_PROGRESS, LINE_FULFILMENT, MAX_LINES, NOT_STARTED, ON_THE_WAY, ORDERS, OPEN, PACKED, PARTIALLY_FULFILLED,
    PARTIALLY_PAID, PARTIALLY_REFUNDED, PAID, PAYMENT_GRACE_MINUTES, PAYMENT_SOURCES, PAYMENTS, PENDING, PROCESSING, QUEUED, REFUNDED, REFUNDS, RETURNED,
    REVIEW, SETTLE_LEASE_SECONDS, SOURCES, STALE_LAPSE_HOURS, UNPAID, OrderError,
    positive_int, to_minor,
)


# ── audit and events ─────────────────────────────────────────────────────────

_transport = None      # tests swap in a fake chat transport

async def _log(db, order: dict, kind: str, actor: str, payload: Optional[dict] = None, dedupe: str = "") -> None:
    await db[AUDIT].insert_one({"_id": uuid.uuid4().hex, "business_id": order["business_id"], "order_id": order["_id"],
                                "type": kind, "actor": actor, "payload": payload or {}, "created_at": utcnow()})
    await events.emit(db, order["business_id"], f"order.{kind}", {"order_id": order["_id"], **(payload or {})},
                      dedupe_key=dedupe or f"{kind}:{order['_id']}:{uuid.uuid4().hex[:8]}")
    if order["_id"] != "export":
        from app.agents.checkout import fees
        if kind in fees.TRIGGERS:
            try:
                await fees.sync(db, order["business_id"], order["_id"])
            except Exception as e:                  # the outbox does it again
                print(f"[Fees] {order['order_number']} not counted yet: {type(e).__name__}: {e}", flush=True)
        try:
            await notify.maybe(db, order["_id"], kind, actor, payload or {}, _transport)
        except Exception as e:
            print(f"[Orders] notification for {kind} failed: {e}", flush=True)


async def get_order(db, business_id: str, order_id: str) -> dict:
    doc = await db[ORDERS].find_one({"_id": order_id, "business_id": business_id})
    if not doc:
        raise OrderError("Order not found.", 404)
    return doc


async def get_by_token(db, token: str) -> dict:
    doc = await db[ORDERS].find_one({"public_token": token}) if token else None
    if not doc:
        raise OrderError("Order not found.", 404)
    return doc


async def timeline(db, business_id: str, order_id: str) -> list[dict]:
    await get_order(db, business_id, order_id)
    return await db[AUDIT].find({"business_id": business_id, "order_id": order_id}).sort("created_at", 1).to_list(500)


# ── totals ───────────────────────────────────────────────────────────────────

def compute_totals(lines: list[dict], fees: int = 0, discount: int = 0, tax: int = 0, fee_rule: Optional[dict] = None) -> dict:
    """fee_rule: the order's own payment fee rule (see checkout.payments.fee). With one, the customer pays the payment
    fees on top, so the shop gets the price it set."""
    from app.agents.checkout.payments.fee import payment_fee
    subtotal = sum(line["line_total"] for line in lines)
    discount = min(discount, subtotal)
    base = subtotal - discount + fees + tax
    extra = payment_fee(subtotal - discount, base, fee_rule)
    return {"subtotal": subtotal, "discount_total": discount, "fees_total": fees, "tax_total": tax, "payment_fee": extra,
            "total": base + extra}


def _money(order: dict) -> dict:
    return compute_totals(order["lines"], order.get("fees_total", 0), order.get("discount_total", 0), order.get("tax_total", 0),
                          order.get("fee_rule"))


async def _snapshot_line(db, business_id: str, raw: dict, now: datetime) -> dict:
    qty = positive_int(raw.get("quantity", 1), "Quantity")
    try:
        item = await get_item(db, business_id, str(raw.get("catalog_item_id") or raw.get("item_id") or ""))
    except CatalogError as e:
        raise OrderError("One of those items isn't in the catalog.", 404, "item_not_found") from e
    if item["status"] != "active":
        raise OrderError(f"{item['name']} isn't for sale right now.", 409, "not_for_sale")
    variant = None
    if raw.get("variant_id"):
        variant = next((v for v in await list_variants(db, business_id, item["_id"]) if v["_id"] == raw["variant_id"]), None)
        if not variant:
            raise OrderError("That option doesn't exist.", 404, "unknown_variant")
    price, currency = effective_price(item, variant)
    unit = to_minor(price)
    return {"id": uuid.uuid4().hex[:12], "catalog_item_id": item["_id"], "variant_id": raw.get("variant_id"),
            "item_type": item["item_type"], "quantity": qty, "currency": currency, "unit_amount": unit,
            "line_total": (unit or 0) * qty, "needs_quote": unit is None,
            "start_at": raw.get("start_at"), "end_at": raw.get("end_at"),
            "fulfilment_status": NOT_STARTED, "reservation_id": None,
            "snapshot": {"name": item["name"], "description": item.get("description", ""), "sku": item.get("sku", ""),
                         "variant": variant["name"] if variant else "", "options": (variant or {}).get("attributes", {}),
                         "billing_interval": item.get("billing_interval", "one_time"), "taken_at": now}}


# ── creation and drafts ──────────────────────────────────────────────────────

async def _next_number(db, business_id: str) -> tuple[int, str]:
    row = await db[COUNTERS].find_one_and_update({"_id": business_id}, {"$inc": {"seq": 1}}, upsert=True,
                                                 return_document=ReturnDocument.AFTER)
    return row["seq"], f"ORD-{row['seq']:05d}"


def _customer(raw: Optional[dict]) -> dict:
    raw = raw or {}
    return {k: str(raw.get(k) or "").strip()[:120] for k in ("name", "phone", "email", "handle", "channel") if raw.get(k)}


def _delivery(raw: Optional[dict]) -> dict:
    raw = raw or {}
    out = {k: str(raw.get(k) or "").strip()[:300] for k in ("method", "recipient", "phone", "address", "instructions") if raw.get(k)}
    return out


def _fee(raw: Optional[dict]) -> int:
    fee = (raw or {}).get("fee")
    if fee in (None, ""):
        return 0
    if not isinstance(fee, (int, float)) or isinstance(fee, bool) or fee < 0:
        raise OrderError("The delivery fee can't be negative.")
    return to_minor(fee)


async def create_order(db, business_id: str, body: dict, actor: str, idempotency_key: str = "",
                       now: Optional[datetime] = None) -> dict:
    now = now or utcnow()
    source = body.get("source") or "dashboard"
    if source not in SOURCES:
        raise OrderError(f"Source must be one of: {', '.join(SOURCES)}.")
    raw_lines = body.get("items") or []
    if not raw_lines or len(raw_lines) > MAX_LINES:
        raise OrderError(f"Add between 1 and {MAX_LINES} items to the order.")
    key = (idempotency_key or "").strip()[:120]
    if key:
        again = await db[ORDERS].find_one({"business_id": business_id, "idempotency_key": key})
        if again:
            return {**again, "idempotent_replay": True}
    lines = [await _snapshot_line(db, business_id, raw, now) for raw in raw_lines]
    currencies = {line["currency"] for line in lines}
    if len(currencies) > 1:
        raise OrderError("One order can't mix currencies.", 409, "mixed_currency")
    delivery = _delivery(body.get("delivery"))
    seq, number = await _next_number(db, business_id)
    doc = {"_id": uuid.uuid4().hex, "business_id": business_id, "order_number": number, "number_scope": f"{business_id}:{seq}",
           "public_token": secrets.token_urlsafe(24), "source": source, "source_ref": str(body.get("source_ref") or "")[:200],
           "customer": _customer(body.get("customer")), "delivery": delivery, "currency": currencies.pop(), "lines": lines,
           "fees_total": _fee(body.get("delivery")), "discount_total": 0, "tax_total": 0, "discounts": [],
           "status": DRAFT, "payment_status": UNPAID, "fulfilment_status": NOT_STARTED, "paid_amount": 0,
           "refunded_amount": 0, "assignee": "", "tags": [], "internal_notes": str(body.get("internal_notes") or "")[:2000],
           "created_by": actor, "created_at": now, "updated_at": now}
    doc["fee_rule"] = await _fee_rule(db, business_id, doc["currency"], body)
    doc.update(_money(doc))
    doc["due_amount"] = doc["total"]
    if key:
        doc["idempotency_key"], doc["idem_scope"] = key, f"{business_id}:{key}"
    try:
        await db[ORDERS].insert_one(doc)
    except DuplicateKeyError:
        return {**(await db[ORDERS].find_one({"business_id": business_id, "idempotency_key": key})), "idempotent_replay": True}
    await _log(db, doc, "created", actor, {"source": source, "source_ref": doc["source_ref"]}, f"created:{doc['_id']}")
    return doc


async def _fee_rule(db, business_id: str, currency: str, body: dict) -> Optional[dict]:
    """The shop's choice of who pays the payment fees, kept on the order. Only naira sales carry Uri's and Squad's fees."""
    if currency != "NGN" or body.get("test"):
        return None
    from app.agents.checkout import switches
    from app.agents.checkout.fees import since
    from app.agents.checkout.payments import accounts, fee_config
    from app.agents.checkout.payments.fee import rule
    company = await accounts.provider()
    cfg = await fee_config.load(db)
    # The company's own fee: the admin's saved override if there is one, otherwise the provider's file rate.
    shape = fee_config.effective_processor(cfg, getattr(company, "FEE", {}) if company else {})
    return rule((await switches.read(db, business_id))["fees_on_customer"], since() is not None, shape, cfg)


async def update_draft(db, business_id: str, order_id: str, body: dict, actor: str) -> dict:
    order = await get_order(db, business_id, order_id)
    if order["status"] not in EDITABLE:
        raise OrderError("A confirmed order can't be edited directly. Use an adjustment.", 409, "not_editable")
    changes: dict[str, Any] = {}
    if "customer" in body:
        changes["customer"] = _customer(body["customer"])
    if "delivery" in body:
        changes["delivery"], changes["fees_total"] = _delivery(body["delivery"]), _fee(body["delivery"])
    if "internal_notes" in body:
        changes["internal_notes"] = str(body["internal_notes"] or "")[:2000]
    if "items" in body:
        raw_lines = body["items"] or []
        if not raw_lines or len(raw_lines) > MAX_LINES:
            raise OrderError(f"Add between 1 and {MAX_LINES} items to the order.")
        changes["lines"] = [await _snapshot_line(db, business_id, raw, utcnow()) for raw in raw_lines]
    merged = {**order, **changes}
    changes.update(_money(merged))
    changes["due_amount"] = changes["total"] - order["paid_amount"]
    changes["updated_at"] = utcnow()
    won = await db[ORDERS].find_one_and_update({"_id": order_id, "status": {"$in": list(EDITABLE)}}, {"$set": changes},
                                               return_document=ReturnDocument.AFTER)
    if not won:
        raise OrderError("A confirmed order can't be edited directly. Use an adjustment.", 409, "not_editable")
    await _log(db, won, "updated", actor, {"fields": sorted(k for k in changes if k not in ("updated_at",))})
    return won


async def set_quote_price(db, business_id: str, order_id: str, line_id: str, unit_amount: float, actor: str) -> dict:
    """A quote-based line has no price until the business approves one."""
    order = await get_order(db, business_id, order_id)
    if order["status"] not in EDITABLE:
        raise OrderError("A confirmed order can't be re-quoted.", 409, "not_editable")
    if not isinstance(unit_amount, (int, float)) or isinstance(unit_amount, bool) or unit_amount < 0:
        raise OrderError("Enter a price of zero or more.")
    lines = order["lines"]
    line = next((x for x in lines if x["id"] == line_id), None)
    if not line:
        raise OrderError("That line isn't on this order.", 404)
    line.update(unit_amount=to_minor(unit_amount), needs_quote=False)
    line["line_total"] = line["unit_amount"] * line["quantity"]
    totals = compute_totals(lines, order["fees_total"], order["discount_total"], order["tax_total"], order.get("fee_rule"))
    await db[ORDERS].update_one({"_id": order_id}, {"$set": {"lines": lines, **totals, "due_amount": totals["total"] - order["paid_amount"],
                                                             "updated_at": utcnow()}})
    await _log(db, order, "quote_priced", actor, {"line_id": line_id, "unit_amount": line["unit_amount"]})
    return await get_order(db, business_id, order_id)


async def send_quote(db, business_id: str, order_id: str, actor: str) -> dict:
    order = await get_order(db, business_id, order_id)
    if any(line["needs_quote"] for line in order["lines"]):
        raise OrderError("Set the quoted price before sending this to the customer.", 409, "quote_needed")
    won = await db[ORDERS].find_one_and_update({"_id": order_id, "status": {"$in": list(EDITABLE)}},
                                               {"$set": {"status": AWAITING_CUSTOMER, "updated_at": utcnow()}},
                                               return_document=ReturnDocument.AFTER)
    if not won:
        raise OrderError(f"This order is {order['status']}.", 409)
    await _log(db, won, "awaiting_customer", actor, {"total": won["total"]}, f"awaiting:{order_id}")
    return won


# ── confirmation: validate, reserve everything or nothing ────────────────────

async def _reserve_all(db, order: dict, actor: str, key: str = "") -> list[dict]:
    """key: a fresh one when holding again for an order whose first holds were let go."""
    made: list[dict] = []
    try:
        for index, line in enumerate(order["lines"]):
            made.append(await reservations.reserve(
                db, order["business_id"], line["catalog_item_id"], line["quantity"], line.get("variant_id"),
                order_id=order["_id"], start_at=line.get("start_at"), end_at=line.get("end_at"), actor=actor,
                idempotency_key=f"order:{order['_id']}:{key + ':' if key else ''}{index}", source="order", customer=order.get("customer")))
    except CatalogError as e:
        for res in made:
            await reservations.release(db, order["business_id"], res["_id"], "Order could not be fully reserved", actor)
        line = order["lines"][len(made)]
        raise OrderError(f"{line['snapshot']['name']}: {e.detail}", e.status, e.reason or "unavailable", line_id=line["id"])
    return made


async def confirm(db, business_id: str, order_id: str, customer_accepted: Any, actor: str,
                  payment_window_hours: int = DEFAULT_PAYMENT_WINDOW_HOURS, now: Optional[datetime] = None) -> dict:
    """Needs explicit acceptance. Prices are re-read from the catalog, so a stale quote can't be honoured silently."""
    if customer_accepted is not True:
        raise OrderError("The customer must accept the order first.", 400, "not_accepted")
    now = now or utcnow()
    order = await get_order(db, business_id, order_id)
    if order["status"] == CONFIRMED or order["status"] in (IN_PROGRESS, COMPLETED):
        return order
    if order["status"] not in EDITABLE:
        raise OrderError(f"This order is {order['status']}.", 409)
    if any(line["needs_quote"] for line in order["lines"]):
        raise OrderError("A quoted price must be approved before this can be confirmed.", 409, "quote_needed")
    claimed = await db[ORDERS].find_one_and_update({"_id": order_id, "status": {"$in": list(EDITABLE)}},
                                                   {"$set": {"status": "confirming", "updated_at": now}},
                                                   return_document=ReturnDocument.BEFORE)
    if not claimed:
        return await get_order(db, business_id, order_id)
    try:
        lines = order["lines"]
        for line in lines:
            fresh = await _snapshot_line(db, business_id, {**line, "item_id": line["catalog_item_id"]}, now)
            if fresh["unit_amount"] is not None and fresh["unit_amount"] != line["unit_amount"]:     # None: the shop quoted this one by hand
                raise OrderError("A price changed since this order was prepared. Review and send it again.", 409, "price_changed")
            line["snapshot"] = fresh["snapshot"]
        made = [] if order.get("test") else await _reserve_all(db, order, actor)     # a test order holds no stock
    except Exception:
        await db[ORDERS].update_one({"_id": order_id}, {"$set": {"status": claimed["status"]}})
        raise
    for line, res in zip(lines, made):
        line["reservation_id"], line["fulfilment_status"] = res["_id"], QUEUED
    for line in lines if order.get("test") else []:
        line["fulfilment_status"] = QUEUED
    paid_now = order["total"] == 0
    await db[ORDERS].update_one({"_id": order_id}, {"$set": {
        "status": CONFIRMED, "lines": lines, "fulfilment_status": QUEUED, "confirmed_at": now, "accepted_at": now,
        "payment_due_at": None if paid_now else now + timedelta(hours=payment_window_hours),
        "payment_status": PAID if paid_now else UNPAID, "updated_at": now}})
    order = await get_order(db, business_id, order_id)
    await _log(db, order, "confirmed", actor, {"total": order["total"]}, f"confirmed:{order_id}")
    return await _commit_if_paid(db, order, actor) if paid_now else order


# ── payment: attempts, verified events, balances ─────────────────────────────

def _tag(business_id: str) -> str:
    """Order numbers repeat across businesses, but a payment reference is looked up by the provider alone."""
    return hashlib.sha1(str(business_id).encode()).hexdigest()[:6]


async def request_payment(db, business_id: str, order_id: str, amount: Optional[int], actor: str, online: Optional[dict] = None) -> dict:
    """Creates a reference to pay against. It never marks anything paid. online: the attempt at a payment company it stands for."""
    order = await get_order(db, business_id, order_id)
    if order["status"] not in OPEN:
        raise OrderError("Confirm the order before asking for payment.", 409, "not_confirmed")
    due = order["total"] - order["paid_amount"]
    if due <= 0:
        raise OrderError("Nothing is owed on this order.", 409, "nothing_due")
    amount = due if amount is None else positive_int(amount, "Amount")
    if amount > due:
        raise OrderError("That's more than the balance due.", 409, "over_balance")
    await _hold_for_payment(db, order, actor)
    # A payment company never accepts a reference twice, so an online one can't be a count two taps might share.
    count = uuid.uuid4().hex[:8] if online else await db[PAYMENTS].count_documents({"order_id": order_id}) + 1
    pay = {"_id": uuid.uuid4().hex, "business_id": business_id, "order_id": order_id, "reference": f"{order['order_number']}-P{count}-{_tag(business_id)}",
           "amount": amount, "currency": order["currency"], "status": PENDING, "source": "", "requested_by": actor,
           "created_at": utcnow(), **({"online": online} if online else {})}
    await db[PAYMENTS].insert_one(pay)
    if order["payment_status"] == UNPAID:
        await db[ORDERS].update_one({"_id": order_id, "payment_status": UNPAID}, {"$set": {"payment_status": PENDING}})
    await db[ORDERS].update_one({"_id": order_id, "payment_due_at": {"$lt": utcnow() + timedelta(minutes=PAYMENT_GRACE_MINUTES)}},
                                {"$set": {"payment_due_at": utcnow() + timedelta(minutes=PAYMENT_GRACE_MINUTES)}})
    await _log(db, order, "payment_requested", actor, {"reference": pay["reference"], "amount": amount})
    return pay


async def _hold_for_payment(db, order: dict, actor: str) -> None:
    """Nobody is asked to pay for something that has since been sold: each line's hold is still good, or taken again."""
    for line in order["lines"]:
        if not line.get("reservation_id"):
            continue
        try:
            await reservations.ensure_held(db, order["business_id"], line["reservation_id"], actor)
        except CatalogError as e:
            if e.reason == "busy":
                raise OrderError(e.detail, 409, "busy")
            raise OrderError(f"{line['snapshot']['name']} is no longer available, so payment can't be requested. "
                             "Change the order or cancel it.", 409, "sold_out")


async def record_payment(db, business_id: str, order_id: str, amount: int, source: str, actor: str, reference: str = "",
                         transaction_id: str = "", method: str = "", note: str = "", currency: str = "") -> dict:
    """Only a provider event or a permitted merchant entry lands here; a chat message or screenshot never does.

    Money a provider says it has taken is always written down, even when it is too much, too late or in the
    wrong currency: refusing the event would leave the customer out of pocket with nothing on the order."""
    if source not in PAYMENT_SOURCES:
        raise OrderError("Payment must come from the provider or be recorded by the business.", 400, "bad_source")
    amount = positive_int(amount, "Amount")
    order = await get_order(db, business_id, order_id)
    verified = source == "provider"
    if order["status"] not in OPEN and not (verified and order["status"] in (CANCELLED, EXPIRED, COMPLETED)):
        raise OrderError("This order isn't open for payment.", 409, "not_open")
    reference = (reference or "").strip()[:120]
    key = (transaction_id or "").strip()[:120]
    if verified and not key:
        if not reference:
            raise OrderError("A provider payment needs a transaction id or a reference.", 400, "no_transaction")
        key = f"ref:{reference}"[:120]           # still countable once
    if key:
        again = await db[PAYMENTS].find_one({"txn_scope": f"{business_id}:{key}"})
        if again:
            return await _settle(db, again, actor)
    due = order["total"] - order["paid_amount"]
    if not verified and amount > due:
        await _log(db, order, "payment_mismatch", actor, {"amount": amount, "due": due, "reference": reference})
        raise OrderError("That payment is more than the balance due and needs a manual review.", 409, "payment_mismatch")
    paid_in = (currency or order["currency"]).strip().upper()
    foreign = paid_in != order["currency"].upper()
    now = utcnow()
    fields = {"status": REVIEW if foreign else PAID, "source": source, "amount": amount, "currency": paid_in, "method": method[:40],
              "note": note[:300], "confirmed_by": actor, "confirmed_at": now, "transaction_id": key,
              "applied": False, "settling_at": now, **({"txn_scope": f"{business_id}:{key}"} if key else {})}
    pay = await _write_payment(db, order, reference, fields)
    return await _settle(db, pay, actor, mine=True) if pay else await get_order(db, business_id, order_id)


async def _write_payment(db, order: dict, reference: str, fields: dict) -> Optional[dict]:
    """Saves the money against the request it answers, or on its own line when that request was already used.
    None when this very transaction was saved by someone else a moment ago."""
    try:
        if reference:
            # A card that failed and then went through on the same reference is one payment, not a stranger.
            pay = await db[PAYMENTS].find_one_and_update(
                {"order_id": order["_id"], "reference": reference, "status": {"$in": [PENDING, FAILED]}},
                {"$set": fields}, return_document=ReturnDocument.AFTER)
            if pay:
                return pay
            if await db[PAYMENTS].find_one({"reference": reference}):
                fields = {**fields, "provider_reference": reference}
                reference = f"{reference}-{uuid.uuid4().hex[:6]}"
        pay = {"_id": uuid.uuid4().hex, "business_id": order["business_id"], "order_id": order["_id"],
               "reference": reference or f"{order['order_number']}-M{uuid.uuid4().hex[:6]}", "created_at": utcnow(), **fields}
        await db[PAYMENTS].insert_one(pay)
        return pay
    except DuplicateKeyError:
        if fields.get("txn_scope") and await db[PAYMENTS].find_one({"txn_scope": fields["txn_scope"]}):
            return None
        raise


async def _settle(db, pay: dict, actor: str, mine: bool = False, now: Optional[datetime] = None) -> dict:
    """Carries a saved payment through to the order: balance, stock, messages. Safe to call again, so a
    crash halfway is finished by the provider's retry or by the sweep. One worker at a time."""
    now = now or utcnow()
    if not mine:
        if pay.get("applied") is not False:
            return await get_order(db, pay["business_id"], pay["order_id"])
        pay = await db[PAYMENTS].find_one_and_update(
            {"_id": pay["_id"], "applied": False, "settling_at": {"$lte": now - timedelta(seconds=SETTLE_LEASE_SECONDS)}},
            {"$set": {"settling_at": now}}, return_document=ReturnDocument.AFTER) or {**pay, "busy": True}
        if pay.get("busy"):
            return await get_order(db, pay["business_id"], pay["order_id"])
    order = await get_order(db, pay["business_id"], pay["order_id"])
    amount = pay["amount"]
    if pay["status"] == REVIEW:
        await db[ORDERS].update_one({"_id": order["_id"]}, {"$addToSet": {"exception_flags": {"line_id": "", "reason": CURRENCY_MISMATCH}}})
        await _log(db, order, "needs_attention", actor, {"reason": CURRENCY_MISMATCH, "amount": amount, "currency": pay["currency"],
                                                         "expected": order["currency"], "reference": pay["reference"]})
    else:
        before = order.get("overpaid_amount", 0)
        order = await _recompute_payment(db, order, actor)
        if order["status"] in (CANCELLED, EXPIRED):
            # The customer paid for an order that was already closed: keep the record and owe them the money back.
            await db[ORDERS].update_one({"_id": order["_id"]}, {"$set": {"refund_due": True}})
            await _log(db, order, "payment_after_cancel", actor, {"amount": amount, "status": order["status"]})
            if pay["source"] == "provider":
                from . import late
                await late.handle(db, await get_order(db, order["business_id"], order["_id"]), amount, actor)
        else:
            await _log(db, order, "payment_status_changed", actor, {"payment_status": order["payment_status"], "amount": amount,
                                                                   "source": pay["source"]})
            extra = order["overpaid_amount"] - before
            if extra > 0:
                await _log(db, order, "payment_overpaid", actor, {"extra": extra, "payment_id": pay["_id"]})
            await _commit_if_paid(db, order, actor)
            if order["payment_status"] == PAID:
                from app.agents.delivery import auto
                auto.right_away(db, order["_id"])      # the rider, if the shop has Uri book them; never holds this up
    await db[PAYMENTS].update_one({"_id": pay["_id"]}, {"$set": {"applied": True, "applied_at": utcnow()}})
    return await get_order(db, order["business_id"], order["_id"])


async def settle_unfinished(db, business_id: Optional[str] = None, now: Optional[datetime] = None) -> int:
    """Payments that were saved but never reached their order, because the app stopped in between."""
    now = now or utcnow()
    flt: dict[str, Any] = {"applied": False, "settling_at": {"$lte": now - timedelta(seconds=SETTLE_LEASE_SECONDS)}}
    if business_id:
        flt["business_id"] = business_id
    done = 0
    for pay in await db[PAYMENTS].find(flt).to_list(200):
        try:
            await _settle(db, pay, "system", now=now)
            done += 1
        except Exception as e:                   # one bad order never holds up the rest
            print(f"[Orders] payment {pay['_id']} could not be applied: {type(e).__name__}: {e}", flush=True)
    return done


async def _recompute_payment(db, order: dict, actor: str) -> dict:
    """The balance always comes from the saved payments, so running it twice changes nothing."""
    paid = sum(p["amount"] for p in await db[PAYMENTS].find({"order_id": order["_id"], "status": PAID}).to_list(500))
    refunded = order.get("refunded_amount", 0)
    kept, total = paid - refunded, order["total"]
    if refunded and kept < total:
        status = REFUNDED if kept <= 0 else PARTIALLY_REFUNDED
    else:
        status = PAID if paid >= total else PARTIALLY_PAID if paid else order["payment_status"]
    if paid >= total:
        await db[PAYMENTS].update_many({"order_id": order["_id"], "status": PENDING}, {"$set": {"status": "closed", "closed_at": utcnow()}})
    over = max(0, kept - total) if order["status"] not in (CANCELLED, EXPIRED) else 0
    await db[ORDERS].update_one({"_id": order["_id"]}, {"$set": {
        "paid_amount": paid, "due_amount": max(0, total - paid), "payment_status": status, "overpaid_amount": over,
        **({"refund_due": True} if over else {"refund_due": False} if order.get("overpaid_amount") and order["status"] not in (CANCELLED, EXPIRED) else {}),
        "updated_at": utcnow()}})
    return await get_order(db, order["business_id"], order["_id"])


async def mark_payment_failed(db, business_id: str, order_id: str, reference: str, actor: str) -> dict:
    order = await get_order(db, business_id, order_id)
    won = await db[PAYMENTS].find_one_and_update({"order_id": order_id, "reference": reference, "status": PENDING},
                                                 {"$set": {"status": FAILED, "failed_at": utcnow()}})
    if won and order["payment_status"] == PENDING:
        still = await db[PAYMENTS].count_documents({"order_id": order_id, "status": PENDING})
        if not still:
            await db[ORDERS].update_one({"_id": order_id}, {"$set": {"payment_status": UNPAID}})
    await _log(db, order, "payment_failed", actor, {"reference": reference})
    return await get_order(db, business_id, order_id)


async def _commit_if_paid(db, order: dict, actor: str) -> dict:
    """Full payment turns every hold into a sale. A line the team still has to approve stays held and is flagged."""
    if order["payment_status"] != PAID:
        return order
    flags = []
    for line in order["lines"]:
        if not line.get("reservation_id"):
            continue
        try:
            try:
                await reservations.commit(db, order["business_id"], line["reservation_id"], actor, order["_id"])
            except CatalogError as e:
                if e.reason != "needs_approval":
                    raise
                # A request-to-book item waits for the team's yes. A verified payment in full on a confirmed order is that yes.
                await reservations.approve(db, order["business_id"], line["reservation_id"], actor)
                await reservations.commit(db, order["business_id"], line["reservation_id"], actor, order["_id"])
        except CatalogError as e:
            flags.append({"line_id": line["id"], "reason": e.reason or e.detail})
    had = order.get("exception_flags") or []
    flags = [f for f in had if not f.get("line_id")] + flags          # a flag about the payment itself is not a line's to clear
    if flags != had:
        await db[ORDERS].update_one({"_id": order["_id"]}, {"$set": {"exception_flags": flags}})
        if flags:
            await _log(db, order, "needs_attention", actor, {"flags": flags})
    return await get_order(db, order["business_id"], order["_id"])


# ── adjustments and revisions ────────────────────────────────────────────────

ADJUSTMENT_KINDS = ("discount", "fee")


async def add_adjustment(db, business_id: str, order_id: str, kind: str, amount: int, reason: str, actor: str) -> dict:
    """A documented change to the total. On a confirmed order it leaves a revision with before and after."""
    if kind not in ADJUSTMENT_KINDS:
        raise OrderError(f"Adjustment must be one of: {', '.join(ADJUSTMENT_KINDS)}.")
    amount = positive_int(amount, "Amount")
    if not (reason or "").strip():
        raise OrderError("Say why this is being adjusted.")
    order = await get_order(db, business_id, order_id)
    if order["status"] in (CANCELLED, EXPIRED, COMPLETED):
        raise OrderError(f"This order is {order['status']}.", 409)
    discount = order["discount_total"] + (amount if kind == "discount" else 0)
    fees = order["fees_total"] + (amount if kind == "fee" else 0)
    totals = compute_totals(order["lines"], fees, discount, order["tax_total"], order.get("fee_rule"))
    if totals["total"] < order["paid_amount"]:
        raise OrderError("That would bring the total below what has already been paid. Refund the difference instead.", 409,
                         "below_paid")
    entry = {"id": uuid.uuid4().hex[:10], "kind": kind, "amount": amount, "reason": reason.strip()[:300], "actor": actor,
             "created_at": utcnow()}
    revision = {"number": len(order.get("revisions", [])) + 1, "reason": entry["reason"], "actor": actor, "created_at": utcnow(),
                "before": {"total": order["total"], "fees_total": order["fees_total"], "discount_total": order["discount_total"]},
                "after": {"total": totals["total"], "fees_total": fees, "discount_total": totals["discount_total"]},
                "customer_acceptance_needed": order["status"] in OPEN and totals["total"] > order["total"]}
    await db[ORDERS].update_one({"_id": order_id}, {"$set": {**totals, "fees_total": fees, "due_amount": max(0, totals["total"] - order["paid_amount"]),
                                                             "updated_at": utcnow()},
                                                    "$push": {"adjustments": entry, "revisions": revision}})
    order = await get_order(db, business_id, order_id)
    await _log(db, order, "adjusted", actor, {"kind": kind, "amount": amount, "reason": entry["reason"], "revision": revision["number"]})
    if order.get("overpaid_amount"):
        order = await _recompute_payment(db, order, actor)          # the new total changes how much extra is owed back
    if order["status"] in OPEN and order["paid_amount"] >= order["total"] and order["payment_status"] not in (PAID, REFUNDED, PARTIALLY_REFUNDED):
        order = await _recompute_payment(db, order, actor)
        order = await _commit_if_paid(db, order, actor)
    return order


# ── fulfilment ───────────────────────────────────────────────────────────────

def _summarise(lines: list[dict]) -> str:
    states = [FULFILLED if line["fulfilment_status"] == RETURNED else line["fulfilment_status"] for line in lines]
    if all(s == FULFILLED for s in states):
        return FULFILLED
    if any(s == DELIVERY_FAILED for s in states):
        return DELIVERY_FAILED
    if any(s == FULFILLED for s in states):
        return PARTIALLY_FULFILLED
    # An order is only as far as its slowest item, so nobody is told "on the way" about half a parcel.
    if all(s == ON_THE_WAY for s in states):
        return ON_THE_WAY
    if all(s in (PACKED, ON_THE_WAY) for s in states):
        return PACKED
    if any(s != QUEUED for s in states):
        return PROCESSING
    return QUEUED


async def update_fulfilment(db, business_id: str, order_id: str, line_id: str, status: str, actor: str,
                            reference: str = "", note: str = "") -> dict:
    order = await get_order(db, business_id, order_id)
    if status in LINE_FULFILMENT and order["status"] in OPEN and not any(x["id"] == line_id for x in order["lines"]):
        raise OrderError("That line isn't on this order.", 404)
    return await _fulfil(db, order, [line_id], status, actor, reference, note)


async def move_on(db, business_id: str, order_id: str, status: str, actor: str, note: str = "") -> dict:
    """The whole parcel at once: everything not delivered yet takes this step, and the customer hears once.
    note: for the customer, such as the rider's name and number."""
    order = await get_order(db, business_id, order_id)
    waiting = [x["id"] for x in order["lines"] if x["fulfilment_status"] not in (FULFILLED, RETURNED)]
    if order["status"] == COMPLETED or not waiting:
        raise OrderError("Everything on this order is already delivered.", 409, "done")
    at, steps = progress.stage(order), (NOT_STARTED, QUEUED, PROCESSING, PACKED, ON_THE_WAY, FULFILLED)
    if status == at:
        return order                                            # a second tap
    if status in steps and at in steps and steps.index(status) < steps.index(at):
        raise OrderError("This order has already moved on. Refresh to see where it is.", 409, "moved_on")
    return await _fulfil(db, order, waiting, status, actor, "", note)


async def _fulfil(db, order: dict, line_ids: list[str], status: str, actor: str, reference: str, note: str) -> dict:
    if status not in LINE_FULFILMENT:
        raise OrderError(f"Status must be one of: {', '.join(LINE_FULFILMENT)}.")
    if order["status"] not in OPEN:
        raise OrderError("Only a confirmed order can be fulfilled.", 409, "not_open")
    if status == FULFILLED and order["payment_status"] != PAID:
        raise OrderError("This order hasn't been paid in full, so it can't be marked fulfilled.", 409, "unpaid")
    before = progress.stage(order)
    for line in (x for x in order["lines"] if x["id"] in line_ids):
        if status == FULFILLED and line.get("reservation_id"):
            try:
                await reservations.fulfil(db, order["business_id"], line["reservation_id"], actor)
            except CatalogError as e:
                raise OrderError(e.detail, e.status, e.reason)
        line.update(fulfilment_status=status, **({"fulfilment_reference": reference[:120]} if reference else {}),
                    **({"fulfilment_note": note[:300]} if note else {}))
    summary = _summarise(order["lines"])
    done = summary == FULFILLED and order["payment_status"] == PAID
    now, note, at = utcnow(), " ".join(note.split())[:200], progress.stage(order)
    # The shop handed it over: the customer says whether it arrived before it is complete (orders/receipt.py).
    wait = done and receipt.asks_customer(order, actor) and (order.get(receipt.FIELD) or {}).get("state") != receipt.CONFIRMED
    done = done and not wait
    change: dict[str, Any] = {"$set": {
        "lines": order["lines"], "fulfilment_status": summary, "updated_at": now,
        **({receipt.FIELD: receipt.started(now)} if wait else {}),
        **({receipt.FIELD: {"state": receipt.CONFIRMED, "by": receipt.BY_CODE, "at": now}} if done and actor == receipt.CHOWDECK else {}),
        "status": COMPLETED if done else IN_PROGRESS if summary != QUEUED else order["status"],
        **({f"steps.{at}": now} if at != before else {}),
        **({"delivery_note": note if status == ON_THE_WAY else ""} if status in (ON_THE_WAY, DELIVERY_FAILED) else {}),
        **({"completed_at": now} if done else {})}}
    if status == DELIVERY_FAILED and before != DELIVERY_FAILED:
        change["$inc"] = {"delivery_tries": 1}                   # a second "on the way" is news again
    await db[ORDERS].update_one({"_id": order["_id"]}, change)
    order = await get_order(db, order["business_id"], order["_id"])
    await _log(db, order, "fulfilment_updated", actor, {"line_id": line_ids[0], "status": status, "lines": len(line_ids)})
    if done:
        await _log(db, order, "completed", actor, {}, f"completed:{order['_id']}")
    if wait:
        await _log(db, order, "receipt_asked", actor, {}, f"asked:{order['_id']}:{now.isoformat()}")
    return order


# ── cancellation and refunds ─────────────────────────────────────────────────

async def _release_lines(db, order: dict, reason: str, actor: str) -> tuple[list, list]:
    released, kept = [], []
    for line in order["lines"]:
        if not line.get("reservation_id"):
            continue
        try:
            await reservations.release(db, order["business_id"], line["reservation_id"], reason or "Order cancelled", actor)
            released.append(line["id"])
        except CatalogError:
            kept.append(line["id"])
    return released, kept


async def _settle_chat_note(db, order: dict) -> None:
    """Once the shop has cancelled or kept the order, the chat's "the customer wants to cancel" note for it is
    answered, so it comes off. A note about anything else in that chat stays. Never breaks the order."""
    ref = order.get("source_ref") or ""
    if order.get("source") != "onebox" or not ref:
        return
    try:
        import re
        from bson import ObjectId
        from app.agents.inbox.entities import CONVERSATIONS
        if not ObjectId.is_valid(ref):
            return
        await db[CONVERSATIONS].update_one(
            {"_id": ObjectId(ref), "workspace_id": order["business_id"],
             "handoff_reason": {"$regex": f"^{re.escape(order['order_number'])}: the customer wants to cancel"}},
            {"$set": {"needs_human": False, "handoff_reason": ""}})
    except Exception as e:
        print(f"[Orders] chat note for {order.get('order_number')} not cleared: {type(e).__name__}: {e}", flush=True)


async def cancel(db, business_id: str, order_id: str, reason: str, actor: str, requested_by: str = "merchant") -> dict:
    order = await get_order(db, business_id, order_id)
    if order["status"] in (CANCELLED, EXPIRED):
        return order
    if order["status"] == COMPLETED:
        raise OrderError("A completed order can't be cancelled. Request a refund instead.", 409, "completed")
    from app.agents.delivery import service as delivery
    await delivery.call_off(db, order, reason, actor)            # nobody collects a cancelled order; raises if it's too late
    released, kept = await _release_lines(db, order, reason, actor)
    paid = (await get_order(db, business_id, order_id))["paid_amount"]
    await db[ORDERS].update_one({"_id": order_id}, {"$set": {
        "status": CANCELLED, "cancelled_at": utcnow(), "cancel_reason": reason[:300], "cancelled_by": actor,
        "cancel_requested_by": requested_by, "refund_due": paid > 0, "overpaid_amount": 0, "updated_at": utcnow()}})
    order = await get_order(db, business_id, order_id)
    await _log(db, order, "cancelled", actor, {"reason": reason[:300], "released": released, "fulfilled_kept": kept,
                                                "refund_due": paid, "requested_by": requested_by}, f"cancelled:{order_id}")
    await _settle_chat_note(db, order)
    return order


async def reopen(db, business_id: str, order_id: str, actor: str) -> dict:
    """Put a placed-but-unpaid order back to editable, so the customer can add to it or change it before paying.
    Releases the stock it was holding, calls off any rider and drops any pending payment page. Refuses the moment
    money or real work is in it — then the customer cancels instead. Already-editable orders are returned as-is."""
    order = await get_order(db, business_id, order_id)
    if order["status"] in EDITABLE:
        return order
    if order["status"] != CONFIRMED:
        raise OrderError(f"This order is {order['status']} and can't be changed now.", 409, "not_reopenable")
    if order["paid_amount"] or order.get("payment_claimed_at") or order["payment_status"] == PAID:
        raise OrderError("A payment has already started on this order, so it can't be changed. Cancel it instead.",
                         409, "has_payment")
    if order["fulfilment_status"] not in (NOT_STARTED, QUEUED) or any(
            line["fulfilment_status"] in (FULFILLED, RETURNED) for line in order["lines"]):
        raise OrderError("This order is already being prepared, so it can't be changed.", 409, "in_progress")
    now = utcnow()
    from app.agents.delivery import service as delivery
    await delivery.call_off(db, order, "Customer reopened the order to change it", actor)
    released, _ = await _release_lines(db, order, "Order reopened to edit", actor)
    for pay in await db[PAYMENTS].find({"order_id": order_id, "status": PENDING}).to_list(50):
        await mark_payment_failed(db, business_id, order_id, pay["reference"], actor)
    order = await get_order(db, business_id, order_id)                       # re-read: payment status may have moved
    for line in order["lines"]:
        line["reservation_id"], line["fulfilment_status"] = None, NOT_STARTED
    await db[ORDERS].update_one({"_id": order_id}, {
        "$set": {"status": AWAITING_CUSTOMER, "lines": order["lines"], "fulfilment_status": NOT_STARTED,
                 "payment_status": UNPAID, "payment_due_at": None, "updated_at": now},
        "$unset": {"confirmed_at": "", "accepted_at": ""}})
    order = await get_order(db, business_id, order_id)
    await _log(db, order, "reopened", actor, {"released": released}, f"reopened:{order_id}:{now.timestamp()}")
    return order


async def waiting_for_ok(db, order: dict) -> list[dict]:
    """The lines held until the shop says yes (items set to "You confirm each order first"). Until then the
    customer isn't asked to pay (checkout's _awaiting_shop). [{line_id, name, reservation_id, until}]"""
    from app.agents.catalog.models import AWAITING, RESERVATIONS
    by_res = {x["reservation_id"]: x for x in order.get("lines") or [] if x.get("reservation_id")}
    if not by_res:
        return []
    rows = await db[RESERVATIONS].find({"_id": {"$in": list(by_res)}, "status": AWAITING}).to_list(50)
    return [{"line_id": by_res[r["_id"]]["id"], "name": by_res[r["_id"]]["snapshot"]["name"], "reservation_id": r["_id"],
             "until": r.get("expires_at")} for r in rows]


async def approve_held(db, business_id: str, order_id: str, actor: str) -> dict:
    """The shop says yes to everything on this order that was waiting for it: the customer can pay now and is told so
    in their chat with the order link. Same as approving each one under Products & Services, Reservations."""
    order = await get_order(db, business_id, order_id)
    if order["status"] not in OPEN:
        raise OrderError("This order is closed.", 409, "closed")
    held = await waiting_for_ok(db, order)
    if not held:
        raise OrderError("Nothing on this order is waiting for your OK.", 409, "nothing_waiting")
    for h in held:
        try:
            await reservations.approve(db, business_id, h["reservation_id"], actor)
        except CatalogError as e:
            raise OrderError(e.detail, e.status, e.reason)
    order = await get_order(db, business_id, order_id)
    await _log(db, order, "shop_approved", actor, {"items": [h["name"] for h in held]}, f"shop_approved:{order_id}")
    return order


async def orders_waiting(db, business_id: str, limit: int = 500) -> list[dict]:
    """Open orders with something held for the shop's OK, oldest answer-by first:
    [{order_id, order_number, items, until}]."""
    from app.agents.catalog.models import AWAITING, RESERVATIONS
    rows = await db[RESERVATIONS].find({"business_id": business_id, "status": AWAITING, "order_id": {"$nin": [None, ""]},
                                        "expires_at": {"$gt": utcnow()}}).sort("expires_at", 1).to_list(limit)
    ids = list(dict.fromkeys(r["order_id"] for r in rows))
    orders = {o["_id"]: o for o in await db[ORDERS].find({"_id": {"$in": ids}, "business_id": business_id,
                                                          "status": {"$in": list(OPEN)}}).to_list(len(ids) or 1)}
    out = []
    for oid in ids:
        if oid not in orders:
            continue
        held = await waiting_for_ok(db, orders[oid])
        if held:
            out.append({"order_id": oid, "order_number": orders[oid]["order_number"], "items": [h["name"] for h in held],
                        "until": min((h["until"] for h in held if h.get("until")), default=None)})
    return out


async def approve_all_held(db, business_id: str, actor: str) -> dict:
    """Approve every open order waiting for the shop's OK, one by one, so one that can't go ahead (sold out in the
    meantime, closed) doesn't stop the rest. Each customer is told they can pay, as with a single Approve."""
    approved, failed = [], []
    for w in await orders_waiting(db, business_id):
        try:
            await approve_held(db, business_id, w["order_id"], actor)
            approved.append(w["order_number"])
        except OrderError as e:
            failed.append({"order_number": w["order_number"], "detail": e.detail})
    return {"approved": approved, "failed": failed}


async def decline_held(db, business_id: str, order_id: str, reason: str, actor: str) -> dict:
    """The shop can't take this order: it is cancelled, the held items go back and the customer is told."""
    order = await get_order(db, business_id, order_id)
    if not await waiting_for_ok(db, order):
        raise OrderError("Nothing on this order is waiting for your OK.", 409, "nothing_waiting")
    return await cancel(db, business_id, order_id, " ".join((reason or "").split())[:300] or "The shop couldn't take this order", actor)


async def keep(db, business_id: str, order_id: str, note: str, actor: str, evidence: Optional[list] = None,
               share: bool = False) -> dict:
    """The customer asked to cancel and the business is going ahead with it. They are told why.
    `evidence`: photo URLs backing the answer; `share`: they go to the customer with it."""
    note, evidence = " ".join((note or "").split())[:300], list(evidence or [])
    won = await db[ORDERS].find_one_and_update(
        {"_id": order_id, "business_id": business_id, "status": {"$in": list(OPEN)}, "cancel_request.status": "asked"},
        {"$set": {"cancel_request.status": "declined", "cancel_request.note": note, "cancel_request.evidence": evidence,
                  "cancel_request.shared": bool(share and evidence),
                  "cancel_request.decided_at": utcnow(), "updated_at": utcnow()}}, return_document=ReturnDocument.AFTER)
    if not won:
        raise OrderError("Nobody is waiting for an answer on this order.", 409, "not_asked")
    await _log(db, won, "cancel_declined", actor, {"note": note, "evidence": evidence, "share": bool(share and evidence)})
    await _settle_chat_note(db, won)
    return won


async def request_refund(db, business_id: str, order_id: str, amount: int, reason: str, actor: str, asking: bool = False) -> dict:
    """A request only. The order's payment position changes when the provider confirms the refund.
    `asking`: above what this person may refund alone, so it waits for someone allowed to approve it."""
    order = await get_order(db, business_id, order_id)
    amount = positive_int(amount, "Amount")
    open_refunds = sum(r["amount"] for r in await db[REFUNDS].find(
        {"order_id": order_id, "status": {"$in": ["asking", "requested", "completed"]}}).to_list(100))
    if amount + open_refunds > order["paid_amount"]:
        raise OrderError("That's more than has been paid.", 409, "over_refund")
    status = "asking" if asking else "requested"
    doc = {"_id": uuid.uuid4().hex, "business_id": business_id, "order_id": order_id, "amount": amount, "reason": reason[:300],
           "status": status, "requested_by": actor, "created_at": utcnow()}
    await db[REFUNDS].insert_one(doc)
    await _log(db, order, "refund_status_changed", actor, {"status": status, "amount": amount})
    return doc


async def decide_refund(db, business_id: str, order_id: str, refund_id: str, approve: bool, note: str, actor: str,
                        evidence: Optional[list] = None) -> dict:
    """Someone allowed to approves or declines a refund that was asked for. Only one answer counts."""
    order = await get_order(db, business_id, order_id)
    status = "requested" if approve else "declined"
    won = await db[REFUNDS].find_one_and_update(
        {"_id": refund_id, "order_id": order_id, "business_id": business_id, "status": "asking"},
        {"$set": {"status": status, "decided_by": actor, "decided_at": utcnow(), "decision_note": " ".join((note or "").split())[:300],
                  "decision_evidence": list(evidence or [])}},
        return_document=ReturnDocument.AFTER)
    if not won:
        raise OrderError("Nobody is waiting for an answer on this refund.", 409, "not_asking")
    await _log(db, order, "refund_status_changed", actor, {"status": "approved" if approve else "declined", "amount": won["amount"],
                                                            "refund_id": refund_id, "note": won.get("decision_note", ""),
                                                            "evidence": won.get("decision_evidence", [])})
    return won


async def complete_refund(db, business_id: str, order_id: str, refund_id: str, provider_reference: str, actor: str) -> dict:
    """The provider has sent the money back. Only now does the order's payment position change."""
    order = await get_order(db, business_id, order_id)
    won = await db[REFUNDS].find_one_and_update(
        {"_id": refund_id, "order_id": order_id, "business_id": business_id, "status": "requested"},
        {"$set": {"status": "completed", "provider_reference": provider_reference[:120], "completed_at": utcnow()}})
    if not won:
        return order
    refunded = order.get("refunded_amount", 0) + won["amount"]
    full = refunded >= order["paid_amount"]
    closed, kept = order["status"] in (CANCELLED, EXPIRED), order["paid_amount"] - refunded
    over = 0 if closed else max(0, kept - order["total"])
    if not closed and not full and kept >= order["total"]:
        status, owed = PAID, over > 0             # only the extra went back; the order itself is still paid for
    else:
        status, owed = REFUNDED if full else PARTIALLY_REFUNDED, not full and closed and order.get("refund_due", False)
    await db[ORDERS].update_one({"_id": order_id}, {"$set": {
        "refunded_amount": refunded, "payment_status": status, "refund_due": owed, "overpaid_amount": over, "updated_at": utcnow()}})
    order = await get_order(db, business_id, order_id)
    await _log(db, order, "refund_status_changed", actor, {"status": "completed", "amount": won["amount"], "refund_id": refund_id},
               f"refund:{refund_id}")
    return order


async def expire_due(db, business_id: Optional[str] = None, now: Optional[datetime] = None) -> int:
    """Orders nobody paid for within their window are closed and their holds returned, whether or not a
    payment was asked for. Closing and paying race for the same record, so only one of them wins."""
    now = now or utcnow()
    await settle_unfinished(db, business_id, now)
    unpaid = {"$in": [UNPAID, PENDING]}
    flt: dict[str, Any] = {"status": CONFIRMED, "payment_status": unpaid, "payment_due_at": {"$lte": now, "$ne": None}}
    if business_id:
        flt["business_id"] = business_id
    count, reason = 0, "Payment window ended"
    for order in await db[ORDERS].find(flt).to_list(200):
        if await db[PAYMENTS].find_one({"order_id": order["_id"], "status": PAID}):
            order = await _recompute_payment(db, order, "system")      # the money is here; only the order hadn't heard
            await _commit_if_paid(db, order, "system")
            continue
        won = await db[ORDERS].find_one_and_update(
            {"_id": order["_id"], "status": CONFIRMED, "payment_status": unpaid, "payment_due_at": {"$lte": now}},
            {"$set": {"status": EXPIRED, "cancelled_at": utcnow(), "cancel_reason": reason, "cancelled_by": "system",
                      "cancel_requested_by": "system", "refund_due": False, "updated_at": utcnow()}},
            return_document=ReturnDocument.AFTER)
        if not won:
            continue
        released, kept = await _release_lines(db, won, reason, "system")
        await _log(db, won, "cancelled", "system", {
            "reason": reason, "released": released, "fulfilled_kept": kept, "refund_due": 0, "requested_by": "system",
            "quiet": order["payment_due_at"] < now - timedelta(hours=STALE_LAPSE_HOURS)}, f"cancelled:{won['_id']}")
        count += 1
    return count


# ── reading ──────────────────────────────────────────────────────────────────

async def list_orders(db, business_id: str, q: str = "", status: str = "", payment_status: str = "", fulfilment_status: str = "",
                      source: str = "", assignee: str = "", customer_phone: str = "", source_ref: str = "", limit: int = 50, skip: int = 0) -> dict:
    flt: dict[str, Any] = {"business_id": business_id}
    for key, value in (("status", status), ("payment_status", payment_status), ("fulfilment_status", fulfilment_status),
                       ("source", source), ("assignee", assignee), ("customer.phone", customer_phone), ("source_ref", source_ref)):
        if value:
            flt[key] = {"$in": value.split(",")} if key not in ("customer.phone", "source_ref") else value
    if q:
        import re
        rx = {"$regex": re.escape(q.strip()), "$options": "i"}
        flt["$or"] = [{"order_number": rx}, {"customer.name": rx}, {"customer.phone": rx}, {"lines.snapshot.name": rx}]
    total = await db[ORDERS].count_documents(flt)
    rows = await db[ORDERS].find(flt).sort("created_at", -1).skip(max(0, skip)).limit(max(1, min(limit, 200))).to_list(200)
    return {"orders": rows, "total": total}


async def customer_orders(db, business_id: str, phone: str) -> list[dict]:
    return (await list_orders(db, business_id, customer_phone=phone, limit=100))["orders"]


async def assign(db, business_id: str, order_id: str, assignee: str, actor: str) -> dict:
    order = await get_order(db, business_id, order_id)
    await db[ORDERS].update_one({"_id": order_id}, {"$set": {"assignee": assignee[:80], "updated_at": utcnow()}})
    await _log(db, order, "assigned", actor, {"assignee": assignee[:80]})
    return await get_order(db, business_id, order_id)


def export_csv(rows: list[dict]) -> str:
    import csv
    import io
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["order_number", "created_at", "status", "payment_status", "fulfilment_status", "customer", "phone",
                     "currency", "total", "paid", "due", "source"])
    for r in rows:
        writer.writerow([r["order_number"], r["created_at"].isoformat(), r["status"], r["payment_status"], r["fulfilment_status"],
                         _safe(r["customer"].get("name", "")), _safe(r["customer"].get("phone", "")), r["currency"],
                         r["total"] / 100, r["paid_amount"] / 100, r["due_amount"] / 100, r["source"]])
    return out.getvalue()


def _safe(value: str) -> str:
    return "'" + value if value[:1] in ("=", "+", "-", "@") else value
