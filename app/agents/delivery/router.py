"""Delivery API for Onebox. Business-scoped like orders; the owner or a manager changes settings and spends the
balance. Chowdeck's own price and fee ids never leave the server, only the price the business pays."""
from __future__ import annotations

from typing import Any, Optional
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.agents.catalog.models import iso
from app.agents.catalog.router import Ctx, _ctx, _manager
from app.core.auth_bearer import JWTBearer
from app.core.primary_db import primary
from app.dependencies import get_db_dependency

from . import balance, service
from .chowdeck import RelayClient, default_client
from .models import DeliveryError
from .payments import DeliveryTopups

router = APIRouter(prefix="/delivery", tags=["Delivery"])

_JOB_FIELDS = ("status", "price", "tracking_url", "delivery_pin", "driver", "dropoff_address", "created_at", "booked_at",
               "refunded", "cancel_reason", "failure", "needs_review", "order_id", "history", "rider_at", "charged")


def _db(db: AsyncIOMotorDatabase = Depends(get_db_dependency)) -> AsyncIOMotorDatabase:
    return primary(db)


def relay_client() -> RelayClient:
    try:
        return default_client()
    except DeliveryError as e:
        _fail(e)


def payer_email(token: dict = Depends(JWTBearer())) -> str:
    return str((token.get("claims") or {}).get("email") or "")


def _fail(e: DeliveryError):
    raise HTTPException(status_code=e.status, detail=e.detail)


def _clean(value: Any) -> Any:
    if isinstance(value, dict):
        return {("id" if k == "_id" else k): _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return iso(value) if hasattr(value, "isoformat") else value


def _job(job: Optional[dict]) -> Optional[dict]:
    return job and _clean({"id": job["_id"], **{k: job[k] for k in _JOB_FIELDS if k in job}})


@router.get("/settings")
async def get_settings(ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db)) -> dict:
    """With auto_missing: what still has to be added before riders can be booked by themselves."""
    from .auto import readiness
    s = await service.get_settings(db, ctx["business_id"])
    return {**_clean({k: v for k, v in s.items() if k != "_id"}), "auto_missing": await readiness(db, ctx["business_id"], s)}


@router.put("/settings")
async def save_settings(body: dict = Body(...), ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db)) -> dict:
    _manager(ctx)
    try:
        s = await service.save_settings(db, ctx["business_id"], body)
    except DeliveryError as e:
        _fail(e)
    return _clean({k: v for k, v in s.items() if k != "_id"})


@router.get("/balance")
async def get_balance(ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db)) -> dict:
    await DeliveryTopups(db).catch_up(ctx["business_id"])
    rows = await service.statement(db, ctx["business_id"])
    return {"balance": await balance.get(db, ctx["business_id"]), "currency": "NGN", "margin_pct": await service.margin_pct(db),
            "history": [_clean(r) for r in rows]}


TEST_CREDIT_MAX_NGN = 100_000


@router.post("/balance/test-credit")
async def test_credit(body: dict = Body(...), ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db)) -> dict:
    """Staging only: fund the balance without Squad, whose sandbox card has a daily limit. Missing when Squad is live."""
    from app.core.config import settings
    if str(getattr(settings, "SQUAD_MODE", "live")).lower() != "sandbox":
        raise HTTPException(status_code=404, detail="Not Found")
    _manager(ctx)
    amount = body.get("amount_ngn")
    if not isinstance(amount, int) or isinstance(amount, bool) or not 0 < amount <= TEST_CREDIT_MAX_NGN:
        raise HTTPException(status_code=400, detail=f"amount_ngn must be a whole number from 1 to {TEST_CREDIT_MAX_NGN}.")
    now = await balance.credit(db, ctx["business_id"], amount * 100, "adjustment", f"test-credit:{uuid4().hex}")
    return {"balance": now, "currency": "NGN"}


@router.post("/topups")
async def start_topup(body: dict = Body(...), ctx: Ctx = Depends(_ctx), email: str = Depends(payer_email),
                      db: AsyncIOMotorDatabase = Depends(_db)) -> dict:
    _manager(ctx)
    try:
        return await DeliveryTopups(db).start(ctx["business_id"], body.get("amount_ngn"), email)
    except DeliveryError as e:
        _fail(e)


@router.post("/topups/{reference}/verify")
async def verify_topup(reference: str, ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db)) -> dict:
    return await DeliveryTopups(db).confirm(reference, business_id=ctx["business_id"])


@router.post("/quote")
async def quote(body: dict = Body(...), ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db),
                relay: RelayClient = Depends(relay_client)) -> dict:
    try:
        q = await service.quote(db, ctx["business_id"], str(body.get("address") or ""), relay)
    except DeliveryError as e:
        _fail(e)
    return {k: q[k] for k in ("price", "currency", "pickup_address", "dropoff_address")}


@router.get("/orders/{order_id}")
async def order_delivery(order_id: str, ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db)) -> dict:
    job = await service.latest_job(db, ctx["business_id"], order_id)
    if not job:
        raise HTTPException(status_code=404, detail="No delivery has been booked for this order.")
    return _job(job)


@router.get("/orders/{order_id}/auto")
async def order_auto_booking(order_id: str, ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db)) -> dict:
    """Where Uri's own booking of this order's rider stands: why it hasn't happened, how many tries, when the next
    one is. `auto` is null when Uri never tried."""
    from app.agents.orders.models import ORDERS
    from .auto import where
    order = await db[ORDERS].find_one({"_id": order_id, "business_id": ctx["business_id"]}, {"auto_rider": 1})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")
    state = where(order)
    out: dict = {"auto": _clean(state) if state else None}
    if state and state["problem"] == "low_balance":
        out["balance"] = await balance.get(db, ctx["business_id"])
    return out


@router.post("/orders/{order_id}/book")
async def book(order_id: str, ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db),
               relay: RelayClient = Depends(relay_client)) -> dict:
    _manager(ctx)
    try:
        return _job(await service.book(db, ctx["business_id"], order_id, ctx["user_id"], relay))
    except DeliveryError as e:
        _fail(e)


@router.post("/orders/{order_id}/cancel")
async def cancel(order_id: str, body: dict = Body(default={}), ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db),
                 relay: RelayClient = Depends(relay_client)) -> dict:
    _manager(ctx)
    try:
        return _job(await service.cancel(db, ctx["business_id"], order_id, str(body.get("reason") or "Cancelled by the business"),
                                         ctx["user_id"], relay))
    except DeliveryError as e:
        _fail(e)


@router.post("/webhooks/chowdeck")
async def chowdeck_webhook(request: Request, db: AsyncIOMotorDatabase = Depends(_db)) -> dict:
    """Set in Chowdeck's dashboard (Settings, Developer settings) as the webhook address. A signature is checked when
    CHOWDECK_WEBHOOK_SECRET is set; either way the delivery is read back from Chowdeck's API, never from this body."""
    import hashlib
    import hmac
    import json
    from app.core.config import settings
    raw = await request.body()
    key = (getattr(settings, "CHOWDECK_API_KEY", "") or "").strip()
    # In Chowdeck's sandbox the signing secret shown in the console is the test key itself.
    secret = (getattr(settings, "CHOWDECK_WEBHOOK_SECRET", "") or "").strip() or (key if key.startswith("sk_test_") else "")
    if secret:
        sent = (request.headers.get("x-chowdeck-signature") or "").strip()
        want = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sent.lower(), want):
            raise HTTPException(status_code=401, detail="bad signature")
    try:
        payload = json.loads(raw or b"{}")
    except ValueError:
        return {"status": "ignored"}
    try:
        result = await service.heard_from_chowdeck(db, payload, default_client())
    except Exception as e:                      # always answer 200 fast; the 2-minute check catches anything missed
        print(f"[Delivery] Chowdeck webhook not handled: {type(e).__name__}: {e}", flush=True)
        result = "error"
    print(f"[Delivery] Chowdeck webhook {str(payload.get('category') if isinstance(payload, dict) else '')[:40]}: {result}", flush=True)
    return {"status": "ok", "result": result}

