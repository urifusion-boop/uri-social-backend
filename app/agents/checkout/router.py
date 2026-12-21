"""The customer's checkout page. Public: the order's private token is the only key, and answers are never cached."""
from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Response
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.agents.orders import service as orders
from app.agents.orders.models import OrderError
from app.agents.orders.router import _db_ready

from . import service

router = APIRouter(prefix="/checkout", tags=["Checkout"])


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
        return await service.view(db, await orders.get_by_token(db, token), x_checkout_key)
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
