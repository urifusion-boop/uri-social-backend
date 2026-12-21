"""The customer's checkout page. Public: the order's private token is the only key, and answers are never cached."""
from __future__ import annotations

import json

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Request, Response
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.agents.catalog.router import Ctx, _ctx, _manager
from app.agents.orders import service as orders, updates
from app.agents.orders.models import OrderError
from app.agents.orders.router import _db_ready

from . import service
from .payments import accounts, flow

router = APIRouter(prefix="/checkout", tags=["Checkout"])
settings_router = APIRouter(prefix="/checkout-settings", tags=["Checkout"])


def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Robots-Tag"] = "noindex"


def _fail(e: OrderError):
    raise HTTPException(status_code=e.status, detail={"message": e.detail, "reason": e.reason or "",
                                                      "fields": getattr(e, "fields", {})})


@router.get("/{token}")
async def show(token: str, response: Response, x_checkout_key: str = Header(default=""), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    _private(response)
    try:
        return await service.view(db, await flow.refresh(db, await orders.get_by_token(db, token)), x_checkout_key)
    except OrderError as e:
        _fail(e)


@router.patch("/{token}/lines")
async def change_lines(token: str, response: Response, body: dict = Body(...), x_checkout_key: str = Header(default=""),
                       db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    _private(response)
    try:
        return await service.view(db, await service.change_lines(db, token, body.get("lines")), x_checkout_key)
    except OrderError as e:
        _fail(e)


@router.put("/{token}/details")
async def save_details(token: str, response: Response, body: dict = Body(...), x_checkout_key: str = Header(default=""),
                       db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    _private(response)
    try:
        order, key = await service.save_details(db, token, body, x_checkout_key)
        return {**await service.view(db, order, key), "key": key}
    except OrderError as e:
        _fail(e)


@router.post("/{token}/place")
async def place(token: str, response: Response, body: dict = Body(...), x_checkout_key: str = Header(default=""),
                db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    _private(response)
    try:
        return await service.view(db, await service.place(db, token, body.get("expected_total")), x_checkout_key)
    except OrderError as e:
        _fail(e)


@router.post("/{token}/payment-sent")
async def payment_sent(token: str, response: Response, x_checkout_key: str = Header(default=""),
                       db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    _private(response)
    try:
        return await service.view(db, await service.claim_payment(db, token), x_checkout_key)
    except OrderError as e:
        _fail(e)


@router.post("/{token}/returns", status_code=201)
async def ask_return(token: str, response: Response, body: dict = Body(...), x_checkout_key: str = Header(default=""),
                     db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    _private(response)
    try:
        return await service.view(db, await service.ask_return(db, token, body), x_checkout_key)
    except OrderError as e:
        _fail(e)


@router.post("/{token}/pay")
async def pay(token: str, response: Response, body: dict = Body(...), x_checkout_key: str = Header(default=""),
              db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """Starts paying online. pay_url: the payment company's page to open next; empty when an account number is shown instead."""
    _private(response)
    try:
        order = await orders.get_by_token(db, token)
        attempt = await flow.start(db, order, str(body.get("method") or ""))
        return {**await service.view(db, await orders.get_by_token(db, token), x_checkout_key), "pay_url": attempt["online"].get("url", "")}
    except OrderError as e:
        _fail(e)


@router.post("/{token}/pay/test-transfer")
async def pay_test_transfer(token: str, response: Response, x_checkout_key: str = Header(default=""),
                            db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    _private(response)
    try:
        order = await orders.get_by_token(db, token)
        await flow.pretend(db, order)
        return await service.view(db, await flow.refresh(db, order), x_checkout_key)
    except OrderError as e:
        _fail(e)


@router.post("/webhooks/squad")
async def squad_webhook(request: Request, db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """Unsigned on purpose: the message is never believed, it only makes us ask Squad about a payment we started."""
    raw = await request.body()
    try:
        await flow.heard(db, json.loads(raw[:100_000] or b"{}"))
    except ValueError:
        raise HTTPException(status_code=400, detail="Malformed event.")
    return {"response_code": 200, "response_description": "Success"}


# ── the business's side ──────────────────────────────────────────────────────

@settings_router.get("/payouts")
async def payouts(ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    return await accounts.view(db, ctx["business_id"], ctx["role"] in ("owner", "manager"))


@settings_router.put("/payouts")
async def save_payouts(body: dict = Body(...), ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    _manager(ctx)
    try:
        shop = (await service._shop(db, ctx["business_id"]))["name"]
        await accounts.save(db, ctx["business_id"], body, shop, ctx["user_id"])
    except OrderError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)
    return await accounts.view(db, ctx["business_id"], True)


@settings_router.get("/order-updates")
async def order_updates(ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    return await updates.view(db, ctx["business_id"], ctx["role"] in ("owner", "manager"))


@settings_router.put("/order-updates")
async def switch_order_updates(body: dict = Body(...), ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """{on}. Turning it on submits the messages to Meta from the business's own number, so only an owner or manager can."""
    _manager(ctx)
    try:
        return await updates.switch(db, ctx["business_id"], body.get("on") is True, ctx["user_id"])
    except OrderError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)
