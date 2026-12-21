"""Delivery API for Onebox. Business-scoped like orders; the owner or a manager changes settings and spends the
balance. Chowdeck's own price and fee ids never leave the server, only the price the business pays."""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, HTTPException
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
               "refunded", "cancel_reason", "failure", "needs_review", "order_id")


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
    s = await service.get_settings(db, ctx["business_id"])
    return _clean({k: v for k, v in s.items() if k != "_id"})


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
    rows = await balance.history(db, ctx["business_id"])
    return {"balance": await balance.get(db, ctx["business_id"]), "currency": "NGN", "margin_pct": service.margin_pct(),
            "history": [_clean({k: r.get(k) for k in ("kind", "amount", "balance_after", "order_id", "created_at")}) for r in rows]}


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
