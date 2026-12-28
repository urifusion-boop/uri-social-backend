"""Orders API. Business-scoped like the catalog; totals and prices are always computed server-side."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, File, Header, HTTPException, Query, Response, UploadFile
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.agents.catalog.models import iso
from app.agents.catalog.router import Ctx, _ctx, _manager
from app.core.primary_db import primary
from app.dependencies import get_db_dependency

import hashlib
import hmac
import json
import os

from fastapi import Request


from . import cases, evidence, notify, permissions, progress, returns, service
from .indexes import ensure_indexes
from .models import OPEN, REFUNDS, OrderError, positive_int

router = APIRouter(prefix="/orders", tags=["Orders"])


def _db(db: AsyncIOMotorDatabase = Depends(get_db_dependency)) -> AsyncIOMotorDatabase:
    return primary(db)

_INTERNAL = {"idem_scope", "number_scope", "idempotency_key", "checkout_key"}


def _clean(value: Any) -> Any:
    if isinstance(value, dict):
        return {("id" if k == "_id" else k): _clean(v) for k, v in value.items() if k not in _INTERNAL}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return iso(value) if hasattr(value, "isoformat") else value


def _reason(body: dict, what: str) -> str:
    """Saying no to a customer always comes with a reason they can read."""
    note = " ".join(str(body.get("note") or "").split())
    if not note:
        raise HTTPException(status_code=422, detail=f"Add a reason for {what}. The customer sees it.")
    return note


def _fail(e: OrderError):
    raise HTTPException(status_code=e.status, detail=e.detail)


def _public(order: dict) -> dict:
    keep = ("order_number", "status", "payment_status", "fulfilment_status", "currency", "subtotal", "discount_total",
            "fees_total", "tax_total", "payment_fee", "total", "paid_amount", "due_amount", "created_at", "confirmed_at", "payment_due_at")
    lines = [{"name": x["snapshot"]["name"], "variant": x["snapshot"].get("variant", ""), "quantity": x["quantity"],
              "unit_amount": x["unit_amount"], "line_total": x["line_total"], "fulfilment_status": x["fulfilment_status"]}
             for x in order["lines"]]
    return _clean({**{k: order.get(k) for k in keep}, "lines": lines, "customer_name": order["customer"].get("name", "")})


async def _db_ready(db: AsyncIOMotorDatabase = Depends(_db)) -> AsyncIOMotorDatabase:
    await ensure_indexes(db)
    return db


def _signed(secret: str, raw: bytes, header: str) -> bool:
    expected = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header or "")


@router.post("/webhooks/payments")
async def payment_webhook(request: Request, x_uri_signature: str = Header(default=""),
                          db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """Verified provider events are the only way a payment or refund is confirmed from outside."""
    secret = os.getenv("ORDERS_PAYMENT_WEBHOOK_SECRET", "")
    if not secret:
        raise HTTPException(status_code=503, detail="Payment webhooks are not configured.")
    raw = await request.body()
    if not _signed(secret, raw, x_uri_signature):
        raise HTTPException(status_code=401, detail="Bad signature.")
    try:
        event = json.loads(raw)
        biz, kind, order_id = str(event["business_id"]), str(event["type"]), str(event["order_id"])
        actor = f"provider:{str(event.get('provider') or 'psp')[:30]}"
        if kind == "payment.succeeded":
            currency = str(event["currency"])          # money without a currency can't be checked, so it isn't accepted
            if len(currency.strip()) != 3:
                raise ValueError("currency")
            order = await service.record_payment(db, biz, order_id, event["amount"], "provider", actor, reference=str(event.get("reference") or ""),
                                                 transaction_id=str(event.get("transaction_id") or ""), method=str(event.get("method") or ""),
                                                 currency=currency)
        elif kind == "payment.failed":
            order = await service.mark_payment_failed(db, biz, order_id, str(event.get("reference") or ""), actor)
        elif kind == "refund.completed":
            order = await service.complete_refund(db, biz, order_id, str(event["refund_id"]), str(event.get("provider_reference") or ""), actor)
        else:
            raise HTTPException(status_code=400, detail="Unknown event type.")
    except (KeyError, ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Malformed event.")
    except OrderError as e:
        _fail(e)
    return {"status": "ok", "payment_status": order["payment_status"]}


@router.get("/public/{token}")
async def public_order(token: str, db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    try:
        return _public(await service.get_by_token(db, token))
    except OrderError as e:
        _fail(e)


@router.post("", status_code=201)
async def create_order(body: dict = Body(...), idempotency_key: str = Header(default="", alias="Idempotency-Key"),
                       ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    try:
        return _clean(await service.create_order(db, ctx["business_id"], body, ctx["user_id"], idempotency_key))
    except OrderError as e:
        _fail(e)


@router.get("")
async def list_orders(q: str = "", status: str = "", payment_status: str = "", fulfilment_status: str = "", source: str = "",
                      assignee: str = "", source_ref: str = "", limit: int = Query(50, le=200), skip: int = 0, ctx: Ctx = Depends(_ctx),
                      db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    await service.expire_due(db, ctx["business_id"])
    out = await service.list_orders(db, ctx["business_id"], q, status, payment_status, fulfilment_status, source, assignee,
                                    source_ref=source_ref, limit=limit, skip=skip)
    asked = await returns.waiting(db, ctx["business_id"], [o["_id"] for o in out["orders"]])
    return {"orders": [_clean({k: v for k, v in o.items() if k != "lines"} | {
                "line_count": len(o["lines"]), "way": progress.way(o), "return_asked": o["_id"] in asked}) for o in out["orders"]],
            "total": out["total"]}


@router.get("/cases")
async def list_cases(state: str = "", type: str = "", q: str = "", ctx: Ctx = Depends(_ctx),
                     db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """Compliance: cancels, returns, refunds, "not received" and failed deliveries, most pressing first."""
    if state and state not in cases.STATES:
        raise HTTPException(status_code=422, detail="Unknown state.")
    if type and type not in cases.TYPES:
        raise HTTPException(status_code=422, detail="Unknown case type.")
    return _clean(await cases.list_cases(db, ctx["business_id"], state, type, q))


@router.get("/waiting")
async def orders_waiting(ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """Orders held for the shop's OK (items set to "You confirm each order first"), for the Approve all bar."""
    rows = await service.orders_waiting(db, ctx["business_id"])
    return {"orders": _clean(rows), "total": len(rows)}


@router.post("/approve-all")
async def approve_all(ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """Says yes to every order waiting for the shop's OK. Each customer is told they can pay."""
    _manager(ctx)
    return await service.approve_all_held(db, ctx["business_id"], ctx["user_id"])


@router.get("/export")
async def export_orders(ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> Response:
    _manager(ctx)
    rows = (await service.list_orders(db, ctx["business_id"], limit=200))["orders"]
    await service._log(db, {"_id": "export", "business_id": ctx["business_id"]}, "exported", ctx["user_id"], {"rows": len(rows)})
    return Response(content=service.export_csv(rows), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=orders.csv"})


@router.get("/{order_id}")
async def get_order(order_id: str, ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    try:
        order = _clean(await service.get_order(db, ctx["business_id"], order_id))
    except OrderError as e:
        _fail(e)
    payments = await db["order_payments"].find({"order_id": order_id}).sort("created_at", 1).to_list(100)
    refunds = await db["order_refunds"].find({"order_id": order_id}).sort("created_at", 1).to_list(100)
    from app.agents.checkout.fees import on_sale
    raw = await service.get_order(db, ctx["business_id"], order_id)
    waiting = await service.waiting_for_ok(db, raw) if raw["status"] in OPEN else []
    return {**order, "way": progress.way(raw), "stage": progress.stage(raw), "next_step": progress.next_step(raw) if raw["status"] in OPEN else "",
            "payments": _clean(payments), "refunds": _clean(refunds), "uri_fee": on_sale(raw), "waiting_for_ok": _clean(waiting)}


@router.patch("/{order_id}")
async def update_order(order_id: str, body: dict = Body(...), ctx: Ctx = Depends(_ctx),
                       db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    try:
        if "assignee" in body:
            _manager(ctx)
            return _clean(await service.assign(db, ctx["business_id"], order_id, str(body["assignee"] or ""), ctx["user_id"]))
        return _clean(await service.update_draft(db, ctx["business_id"], order_id, body, ctx["user_id"]))
    except OrderError as e:
        _fail(e)


@router.post("/{order_id}/quote")
async def quote(order_id: str, body: dict = Body(default={}), ctx: Ctx = Depends(_ctx),
                db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    try:
        if body.get("line_id"):
            _manager(ctx)
            await service.set_quote_price(db, ctx["business_id"], order_id, str(body["line_id"]), body.get("unit_price"), ctx["user_id"])
        return _clean(await service.send_quote(db, ctx["business_id"], order_id, ctx["user_id"]))
    except OrderError as e:
        _fail(e)


@router.post("/{order_id}/confirm")
async def confirm_order(order_id: str, body: dict = Body(default={}), ctx: Ctx = Depends(_ctx),
                        db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    try:
        return _clean(await service.confirm(db, ctx["business_id"], order_id, body.get("customer_accepted"), ctx["user_id"]))
    except OrderError as e:
        _fail(e)


@router.post("/{order_id}/payment-requests", status_code=201)
async def payment_request(order_id: str, body: dict = Body(default={}), ctx: Ctx = Depends(_ctx),
                          db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    try:
        return _clean(await service.request_payment(db, ctx["business_id"], order_id, body.get("amount"), ctx["user_id"]))
    except OrderError as e:
        _fail(e)


@router.post("/{order_id}/payments")
async def record_offline_payment(order_id: str, body: dict = Body(...), ctx: Ctx = Depends(_ctx),
                                 db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """Cash or transfer the business saw itself. Labelled merchant-recorded, never provider-verified."""
    _manager(ctx)
    try:
        return _clean(await service.record_payment(
            db, ctx["business_id"], order_id, body.get("amount"), "merchant_recorded", ctx["user_id"],
            reference=str(body.get("reference") or ""), method=str(body.get("method") or ""), note=str(body.get("note") or "")))
    except OrderError as e:
        _fail(e)


@router.post("/{order_id}/adjustments")
async def adjustment(order_id: str, body: dict = Body(...), ctx: Ctx = Depends(_ctx),
                     db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    _manager(ctx)
    try:
        return _clean(await service.add_adjustment(db, ctx["business_id"], order_id, str(body.get("kind") or ""), body.get("amount"),
                                                   str(body.get("reason") or ""), ctx["user_id"]))
    except OrderError as e:
        _fail(e)


@router.post("/{order_id}/fulfilments")
async def fulfilment(order_id: str, body: dict = Body(...), ctx: Ctx = Depends(_ctx),
                     db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    try:
        return _clean(await service.update_fulfilment(db, ctx["business_id"], order_id, str(body.get("line_id") or ""),
                                                      str(body.get("status") or ""), ctx["user_id"],
                                                      str(body.get("reference") or ""), str(body.get("note") or "")))
    except OrderError as e:
        _fail(e)


@router.post("/{order_id}/next-step")
async def next_step(order_id: str, body: dict = Body(...), ctx: Ctx = Depends(_ctx),
                    db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """The whole order takes one step, and the customer gets one message about it."""
    try:
        return _clean(await service.move_on(db, ctx["business_id"], order_id, str(body.get("status") or ""), ctx["user_id"],
                                            str(body.get("note") or "")))
    except OrderError as e:
        _fail(e)


@router.post("/{order_id}/receipt/ask-again")
async def ask_again(order_id: str, ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """After the customer said it hasn't arrived and the shop sorted it out: ask them once more."""
    from app.agents.orders import receipt
    try:
        return _clean(await receipt.ask_again(db, await service.get_order(db, ctx["business_id"], order_id), ctx["user_id"]))
    except OrderError as e:
        _fail(e)


@router.post("/{order_id}/cancel")
async def cancel_order(order_id: str, body: dict = Body(default={}), ctx: Ctx = Depends(_ctx),
                       db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    try:
        order = await service.get_order(db, ctx["business_id"], order_id)
        if order["paid_amount"] > 0:
            _manager(ctx)
        return _clean(await service.cancel(db, ctx["business_id"], order_id, str(body.get("reason") or ""), ctx["user_id"]))
    except OrderError as e:
        _fail(e)


@router.post("/{order_id}/approve")
async def approve_order(order_id: str, ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """Says yes to the items held for the shop's OK, from the order window. The customer can pay and is told."""
    _manager(ctx)
    try:
        return _clean(await service.approve_held(db, ctx["business_id"], order_id, ctx["user_id"]))
    except OrderError as e:
        _fail(e)


@router.post("/{order_id}/decline")
async def decline_order(order_id: str, body: dict = Body(default={}), ctx: Ctx = Depends(_ctx),
                        db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """The shop can't take an order that was waiting for its OK: cancelled, items back, customer told."""
    _manager(ctx)
    try:
        return _clean(await service.decline_held(db, ctx["business_id"], order_id, str(body.get("reason") or ""), ctx["user_id"]))
    except OrderError as e:
        _fail(e)


@router.post("/{order_id}/keep")
async def keep_order(order_id: str, body: dict = Body(default={}), ctx: Ctx = Depends(_ctx),
                     db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """Answers "please cancel" with no. Saying yes is /cancel."""
    _manager(ctx)
    try:
        note = _reason(body, "keeping the order")
        shots = await evidence.urls(db, ctx["business_id"], order_id, body.get("evidence"))
        return _clean(await service.keep(db, ctx["business_id"], order_id, note, ctx["user_id"], shots, bool(body.get("share"))))
    except OrderError as e:
        _fail(e)


@router.post("/{order_id}/refund-requests", status_code=201)
async def refund_request(order_id: str, body: dict = Body(...), ctx: Ctx = Depends(_ctx),
                         db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """Within this person's limit it goes ahead; above it, it waits for someone allowed to approve it."""
    try:
        amount = positive_int(body.get("amount"), "Amount")
        order = await service.get_order(db, ctx["business_id"], order_id)
        asking = not await permissions.can_refund(db, ctx["business_id"], ctx["role"], order_id, amount)
        doc = await service.request_refund(db, ctx["business_id"], order_id, amount, str(body.get("reason") or ""), ctx["user_id"], asking)
    except OrderError as e:
        _fail(e)
    if asking:
        await permissions.tell_owner(db, ctx["business_id"], f"Refund to approve on {order['order_number']}",
                                     f"Someone in your team asked to refund ₦{amount / 100:,.0f}. Approve or decline it on the order.")
    return _clean(doc)


@router.post("/{order_id}/returns", status_code=201)
async def request_return(order_id: str, body: dict = Body(...), ctx: Ctx = Depends(_ctx),
                         db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    try:
        return _clean(await returns.request_return(db, ctx["business_id"], order_id, str(body.get("line_id") or ""),
                                                   body.get("quantity", 1), str(body.get("reason") or ""), ctx["user_id"]))
    except OrderError as e:
        _fail(e)


@router.get("/{order_id}/returns")
async def order_returns(order_id: str, ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    return {"returns": _clean(await returns.list_returns(db, ctx["business_id"], order_id))}


@router.post("/returns/{return_id}/{action}")
async def return_action(return_id: str, action: str, body: dict = Body(default={}), ctx: Ctx = Depends(_ctx),
                        db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    _manager(ctx)
    biz, actor = ctx["business_id"], ctx["user_id"]
    try:
        if action in ("approve", "reject"):
            note = _reason(body, "turning down the return") if action == "reject" else str(body.get("note") or "")
            ret = await returns.get_return(db, biz, return_id)
            shots = await evidence.urls(db, biz, ret["order_id"], body.get("evidence"))
            return _clean(await returns.decide(db, biz, return_id, action == "approve", note, actor, shots, bool(body.get("share"))))
        if action == "receive":
            return _clean(await returns.receive(db, biz, return_id, actor))
        if action == "resolve":
            return _clean(await returns.resolve(db, biz, return_id, str(body.get("disposition") or ""), actor))
    except OrderError as e:
        _fail(e)
    raise HTTPException(status_code=404, detail="Unknown action.")


@router.post("/{order_id}/refunds/{refund_id}/complete")
async def complete_refund(order_id: str, refund_id: str, body: dict = Body(default={}), ctx: Ctx = Depends(_ctx),
                          db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """For a refund the business paid out itself (cash or a manual transfer); marked as such, not provider-confirmed."""
    _manager(ctx)
    try:
        return _clean(await service.complete_refund(db, ctx["business_id"], order_id, refund_id,
                                                    "manual:" + str(body.get("reference") or ""), ctx["user_id"]))
    except OrderError as e:
        _fail(e)


@router.post("/{order_id}/evidence", status_code=201)
async def add_evidence(order_id: str, file: UploadFile = File(...), ctx: Ctx = Depends(_ctx),
                       db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """A photo backing a decision (dispatch photo, rider's proof, chat screenshot). Returns {id, url}."""
    _manager(ctx)
    try:
        return await evidence.add(db, ctx["business_id"], order_id, await file.read(evidence.EVIDENCE_BYTES + 1), ctx["user_id"])
    except OrderError as e:
        _fail(e)


# What the customer would be sent for each decision, before the shop sends it.
_PREVIEW = {"keep": ("cancel_declined", {}), "cancel": ("cancelled", {"requested_by": "customer"}),
            "reject_return": ("return_status_changed", {"status": "rejected"}),
            "approve_return": ("return_status_changed", {"status": "approved"}),
            "receive_return": ("return_status_changed", {"status": "received"}),
            "resolve_return": ("return_status_changed", {"status": "resolved"}),
            "refund_sent": ("refund_status_changed", {"status": "completed"}),
            "ask_again": ("receipt_asked", {})}


@router.post("/{order_id}/message-preview")
async def message_preview(order_id: str, body: dict = Body(default={}), ctx: Ctx = Depends(_ctx),
                          db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """{action, note, return_id, refund_id} → the exact text the customer would get, or "" when they get nothing."""
    action = str(body.get("action") or "")
    if action not in _PREVIEW:
        return {"text": "", "to": ""}
    try:
        order = await service.get_order(db, ctx["business_id"], order_id)
        kind, payload = _PREVIEW[action]
        payload = {**payload, "note": " ".join(str(body.get("note") or "").split())[:300]}
        if body.get("return_id"):
            ret = await returns.get_return(db, ctx["business_id"], str(body["return_id"]))
            payload |= {"item": returns.item_name(order, ret), "return_id": ret["_id"]}
        if action == "refund_sent" and body.get("refund_id"):
            ref = await db[REFUNDS].find_one({"_id": str(body["refund_id"]), "order_id": order_id})
            payload |= {"amount": (ref or {}).get("amount", 0), "refund_id": str(body["refund_id"])}
        if action == "cancel":
            payload |= {"reason": payload["note"]}
        _, text = notify.message_for(kind, order, payload, ctx["user_id"])
    except OrderError as e:
        _fail(e)
    c = order.get("customer") or {}
    return {"text": text, "to": c.get("name") or c.get("phone", "")}


@router.get("/{order_id}/notifications")
async def order_notifications(order_id: str, ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    return {"notifications": _clean(await notify.history(db, ctx["business_id"], order_id))}


@router.get("/{order_id}/events")
async def order_events(order_id: str, ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    try:
        return {"events": _clean(await service.timeline(db, ctx["business_id"], order_id))}
    except OrderError as e:
        _fail(e)


# After /refunds/{id}/complete, which this path would otherwise catch.
@router.post("/{order_id}/refunds/{refund_id}/{decision}")
async def decide_refund(order_id: str, refund_id: str, decision: str, body: dict = Body(default={}), ctx: Ctx = Depends(_ctx),
                        db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """approve or decline a refund someone asked for. Only a person who could have sent it alone may answer."""
    if decision not in ("approve", "decline"):
        raise HTTPException(status_code=404, detail="Unknown action.")
    asked = await db[REFUNDS].find_one({"_id": refund_id, "order_id": order_id, "business_id": ctx["business_id"]})
    if not asked:
        raise HTTPException(status_code=404, detail="Refund not found.")
    if asked.get("requested_by") == ctx["user_id"] and ctx["role"] != permissions.OWNER:
        raise HTTPException(status_code=403, detail="Someone else has to answer your own request.")
    if not await permissions.can_refund(db, ctx["business_id"], ctx["role"], order_id, asked["amount"], leave_out=refund_id):
        raise HTTPException(status_code=403, detail="This refund is above what you can approve. The owner can.")
    try:
        note = _reason(body, "declining the refund") if decision == "decline" else str(body.get("note") or "")
        shots = await evidence.urls(db, ctx["business_id"], order_id, body.get("evidence"))
        return _clean(await service.decide_refund(db, ctx["business_id"], order_id, refund_id, decision == "approve",
                                                  note, ctx["user_id"], shots))
    except OrderError as e:
        _fail(e)
