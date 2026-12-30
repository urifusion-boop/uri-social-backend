"""The customer's checkout page. Public: the order's private token is the only key, and answers are never cached."""
from __future__ import annotations

import json
from typing import Optional

from fastapi import APIRouter, Body, Depends, File, Header, HTTPException, Request, Response, UploadFile
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.agents.catalog.router import Ctx, _ctx, _manager
from app.agents.orders import permissions
from app.agents.orders import service as orders, updates
from app.agents.orders.models import OrderError
from app.agents.orders.router import _db_ready

from . import codes, fees, insights, money_in, pickup, service, shop, switches, test_order
from .payments import accounts, flow

router = APIRouter(prefix="/checkout", tags=["Checkout"])
settings_router = APIRouter(prefix="/checkout-settings", tags=["Checkout"])
shop_router = APIRouter(prefix="/shop", tags=["Checkout"])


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
        order = await orders.get_by_token(db, token)
        await service.opened(db, order)
        await flow.refresh(db, order)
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


@router.post("/{token}/delivery-price")
async def delivery_price(token: str, response: Response, body: dict = Body(...), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """What delivery to this address costs, from the shop's pickup point. Asked while the customer types their address."""
    _private(response)
    try:
        return await service.delivery_price(db, token, body.get("address"))
    except OrderError as e:
        _fail(e)


@router.get("/{token}/shop")
async def order_shop(token: str, response: Response, db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """The shop's items, for "Add more items" on the order page."""
    _private(response)
    try:
        return await shop.for_order(db, token)
    except OrderError as e:
        _fail(e)


@router.post("/{token}/shop/items")
async def order_shop_add(token: str, response: Response, body: dict = Body(...), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    _private(response)
    try:
        return await shop.add_to_order(db, token, body)
    except OrderError as e:
        _fail(e)


@router.patch("/{token}/shop/items")
async def order_shop_change(token: str, response: Response, body: dict = Body(...), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """Change a line's quantity while adding more to the order (0 removes it)."""
    _private(response)
    try:
        return await shop.change_in_order(db, token, body)
    except OrderError as e:
        _fail(e)


@router.delete("/{token}/shop/items")
async def order_shop_clear(token: str, response: Response, db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """Empty what's being added back to the order in one go."""
    _private(response)
    try:
        return await shop.clear_in_order(db, token)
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


@router.post("/{token}/test-pay")
async def test_pay(token: str, response: Response, x_checkout_key: str = Header(default=""), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """"Pay (test)" on a test order. Refused on any real order."""
    _private(response)
    try:
        return await service.view(db, await test_order.pretend_payment(db, await orders.get_by_token(db, token)), x_checkout_key)
    except OrderError as e:
        _fail(e)


@router.post("/{token}/pay-on-delivery")
async def pay_on_delivery(token: str, response: Response, x_checkout_key: str = Header(default=""),
                          db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """The customer pays when it arrives, or when they collect it. Only where the shop allows it."""
    _private(response)
    try:
        return await service.view(db, await service.choose_on_delivery(db, token), x_checkout_key)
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


@router.post("/{token}/photos", status_code=201)
async def add_photo(token: str, response: Response, file: UploadFile = File(...), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    _private(response)
    try:
        return await service.add_photo(db, token, await file.read(service.PHOTO_BYTES + 1))
    except OrderError as e:
        _fail(e)


@router.put("/{token}/code")
async def use_code(token: str, response: Response, body: dict = Body(...), x_checkout_key: str = Header(default=""),
                   db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    _private(response)
    try:
        return await service.view(db, await service.use_code(db, token, body.get("code")), x_checkout_key)
    except OrderError as e:
        _fail(e)


@router.post("/{token}/received")
async def received(token: str, response: Response, body: dict = Body(default={}), x_checkout_key: str = Header(default=""),
                   db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """{got: true} it arrived; {got: false, note} it hasn't."""
    _private(response)
    try:
        return await service.view(db, await service.received(db, token, body.get("got") is not False, body.get("note", "")), x_checkout_key)
    except OrderError as e:
        _fail(e)


@router.post("/{token}/cancel")
async def cancel(token: str, response: Response, body: dict = Body(...), x_checkout_key: str = Header(default=""),
                 db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    _private(response)
    try:
        return await service.view(db, await service.ask_cancel(db, token, body), x_checkout_key)
    except OrderError as e:
        _fail(e)


@router.post("/{token}/reopen")
async def reopen(token: str, response: Response, x_checkout_key: str = Header(default=""),
                 db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """"Add more items" from the pay page: reopen a placed-but-unpaid order so it can be changed again."""
    _private(response)
    try:
        return await service.view(db, await service.reopen(db, token), x_checkout_key)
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
async def pay_test_transfer(token: str, response: Response, body: Optional[dict] = Body(default=None),
                            x_checkout_key: str = Header(default=""), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    _private(response)
    try:
        order = await orders.get_by_token(db, token)
        await flow.pretend(db, order, str((body or {}).get("account_number") or "")[:20])
        return await service.view(db, await flow.refresh(db, order), x_checkout_key)
    except OrderError as e:
        _fail(e)


@router.post("/webhooks/squad")
async def squad_webhook(request: Request, db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """Unsigned on purpose: the message is never believed, it only makes us ask Squad about a payment we started."""
    raw = await request.body()
    try:
        event = json.loads(raw[:100_000] or b"{}")
        await flow.heard(db, event)
        await fees.heard(db, event)
    except ValueError:
        raise HTTPException(status_code=400, detail="Malformed event.")
    return {"response_code": 200, "response_description": "Success"}


@router.post("/webhooks/paystack")
async def paystack_webhook(request: Request, db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """Like the Squad one: the message is never believed, it only makes us ask Paystack about a payment we started."""
    raw = await request.body()
    try:
        event = json.loads(raw[:100_000] or b"{}")
        await flow.heard(db, event)
        await fees.heard(db, event)
    except ValueError:
        raise HTTPException(status_code=400, detail="Malformed event.")
    return {"status": True}


# ── the business's side ──────────────────────────────────────────────────────

async def _payments(db, ctx: Ctx) -> None:
    if not await permissions.can_change_payments(db, ctx["business_id"], ctx["role"]):
        raise HTTPException(status_code=403, detail="Only the owner can change where money goes.")


@settings_router.get("/payouts")
async def payouts(ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    return await accounts.view(db, ctx["business_id"], await permissions.can_change_payments(db, ctx["business_id"], ctx["role"]))


@settings_router.get("/payouts/resolve")
async def resolve_payout_account(bank_code: str = "", account_number: str = "", ctx: Ctx = Depends(_ctx),
                                 db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    await _payments(db, ctx)
    try:
        return await accounts.resolve(bank_code, account_number)
    except OrderError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)


@settings_router.put("/payouts")
async def save_payouts(body: dict = Body(...), ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    await _payments(db, ctx)
    try:
        shop = (await service._shop(db, ctx["business_id"]))["name"]
        await accounts.save(db, ctx["business_id"], body, shop, ctx["user_id"])
    except OrderError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)
    return await accounts.view(db, ctx["business_id"], True)


@settings_router.delete("/payouts")
async def unlink_payouts(ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    await _payments(db, ctx)
    await accounts.unlink(db, ctx["business_id"], ctx["user_id"])
    return await accounts.view(db, ctx["business_id"], True)


@settings_router.get("/fees")
async def uri_fees(before: str = "", ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """What the business owes Uri, newest line first. before: the `next` of the page above."""
    _manager(ctx)
    return await fees.statement(db, ctx["business_id"], True, before)


@settings_router.get("/insights")
async def sales_insights(days: int = 30, ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """Sales from chats over the last 7, 30 or 90 days: totals, each step from asking to delivery, apps, why people didn't pay."""
    _manager(ctx)
    try:
        return await insights.sales(db, ctx["business_id"], days)
    except OrderError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)


@settings_router.get("/team-rules")
async def team_rules(ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """Who can do what. Everyone in the team may read it, to know what they can do; only the owner changes it."""
    return await permissions.view(db, ctx["business_id"], ctx["role"], ctx["user_id"])


@settings_router.put("/team-rules")
async def save_team_rules(body: dict = Body(...), ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    if ctx["role"] != permissions.OWNER:
        raise HTTPException(status_code=403, detail="Only the owner can change who can do what.")
    try:
        await permissions.save(db, ctx["business_id"], body, ctx["user_id"])
    except OrderError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)
    return await permissions.view(db, ctx["business_id"], ctx["role"], ctx["user_id"])


@settings_router.get("/money-in")
async def money_in_month(month: str = "", ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """One month of money in: what customers paid, what came off, what the shop keeps. month: 2026-12, this month if left out."""
    _manager(ctx)
    try:
        return await money_in.month(db, ctx["business_id"], month)
    except OrderError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)


@settings_router.post("/fees/pay")
async def pay_uri_fees(ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    _manager(ctx)
    try:
        return {"url": await fees.pay(db, ctx["business_id"], ctx["user_id"])}
    except OrderError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)


@settings_router.get("/pickup-hours")
async def pickup_hours(ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """The days and hours customers can come for a pickup. No days: customers aren't asked for a time."""
    return {**await pickup.read(db, ctx["business_id"]), "can_edit": ctx["role"] in ("owner", "manager")}


@settings_router.put("/pickup-hours")
async def save_pickup_hours(body: dict = Body(...), ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """{days: [0..6] (Monday is 0), from: "09:00", to: "18:00"}"""
    _manager(ctx)
    try:
        return {**await pickup.save(db, ctx["business_id"], body, ctx["user_id"]), "can_edit": True}
    except OrderError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)


@settings_router.post("/test-order", status_code=201)
async def place_test_order(ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """A real order page for one of the shop's own products, where nothing real happens. {url}: open it."""
    try:
        return await test_order.start(db, ctx["business_id"], ctx["user_id"])
    except OrderError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)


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


async def _selling(db, ctx: Ctx) -> dict:
    on = await switches.read(db, ctx["business_id"])
    return {**on, "channels": [{"key": k, "name": v, "on": k not in on["channels_off"]} for k, v in switches.CHANNELS.items()],
            "codes": await codes.listed(db, ctx["business_id"]), "can_edit": ctx["role"] in ("owner", "manager")}


@settings_router.get("/selling")
async def selling(ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """Buy buttons in the chat, pausing checkout, buying on each chat app, pay on delivery, and the discount codes."""
    return await _selling(db, ctx)


@settings_router.put("/selling")
async def save_selling(body: dict = Body(...), ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """{buttons, paused, channels_off: ["instagram"], on_delivery}: only the ones sent change."""
    _manager(ctx)
    try:
        await switches.save(db, ctx["business_id"], body, ctx["user_id"])
    except OrderError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)
    return await _selling(db, ctx)


@settings_router.post("/codes", status_code=201)
async def add_code(body: dict = Body(...), ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    _manager(ctx)
    try:
        await codes.create(db, ctx["business_id"], body, ctx["user_id"])
    except OrderError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)
    return await _selling(db, ctx)


@settings_router.patch("/codes/{code}")
async def turn_code(code: str, body: dict = Body(...), ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    _manager(ctx)
    try:
        await codes.turn(db, ctx["business_id"], code, body.get("on") is True)
    except OrderError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)
    return await _selling(db, ctx)


@settings_router.delete("/codes/{code}")
async def delete_code(code: str, ctx: Ctx = Depends(_ctx), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    _manager(ctx)
    await codes.delete(db, ctx["business_id"], code)
    return await _selling(db, ctx)


# ── the shop page a chat links to ────────────────────────────────────────────

@shop_router.get("/{token}")
async def shop_page(token: str, response: Response, db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """Everything the shop sells: photo, description, options and price, never how many are left."""
    _private(response)
    try:
        return await shop.view(db, token)
    except OrderError as e:
        _fail(e)


@shop_router.post("/{token}/items")
async def shop_add(token: str, response: Response, body: dict = Body(...), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """Into this chat's bag. Answers with the bag: how many items, what they come to, and its order link token."""
    _private(response)
    try:
        return await shop.add(db, token, body)
    except OrderError as e:
        _fail(e)


@shop_router.patch("/{token}/items")
async def shop_change(token: str, response: Response, body: dict = Body(...), db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """Change quantities in this chat's cart (quantity 0 removes the line). Answers with the bag."""
    _private(response)
    try:
        return await shop.change(db, token, body)
    except OrderError as e:
        _fail(e)


@shop_router.delete("/{token}/items")
async def shop_clear(token: str, response: Response, db: AsyncIOMotorDatabase = Depends(_db_ready)) -> dict:
    """Empty this chat's cart. Answers with the (now empty) bag."""
    _private(response)
    try:
        return await shop.clear(db, token)
    except OrderError as e:
        _fail(e)
