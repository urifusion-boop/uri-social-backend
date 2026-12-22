"""A test order: the shop sees exactly what a customer sees, on one of its own products, and nothing real happens.
No stock is held, the payment is pretend, Uri charges nothing, no rider can be booked and no customer is messaged."""
from __future__ import annotations

from app.agents.catalog.models import ITEMS
from app.agents.orders import service as orders
from app.agents.orders.models import ORDERS, OrderError, PAID

from .links import checkout_link

LOOK = 50


async def _something_to_buy(db, business_id: str) -> tuple[dict, dict]:
    """The first active product that can be bought right now, and how."""
    from .chat_buttons import options
    async for item in db[ITEMS].find({"business_id": business_id, "status": "active"}).sort("created_at", 1).limit(LOOK):
        found, ways = await options(db, business_id, item["_id"])
        if ways:
            return found, ways[0]
    raise OrderError("Add a product with a price that's in stock first, then try a test order.", 409, "no_products")


async def start(db, business_id: str, actor: str) -> dict:
    item, way = await _something_to_buy(db, business_id)
    made = await orders.create_order(db, business_id, {
        "source": "dashboard", "customer": {"name": "Test customer"},
        "items": [{"catalog_item_id": item["_id"], "variant_id": (way["variant"] or {}).get("_id"), "quantity": 1}]}, actor)
    await db[ORDERS].update_one({"_id": made["_id"]}, {"$set": {"test": True}})
    quoted = await orders.send_quote(db, business_id, made["_id"], actor)
    return {"id": quoted["_id"], "order_number": quoted["order_number"], "url": checkout_link(quoted)}


async def pretend_payment(db, order: dict) -> dict:
    """The "Pay (test)" button: recorded as a payment the shop made itself, so no money is involved anywhere."""
    if not order.get("test"):
        raise OrderError("Only a test order can be paid this way.", 403, "not_test")
    if order["payment_status"] == PAID or order["due_amount"] <= 0:
        return order
    return await orders.record_payment(db, order["business_id"], order["_id"], order["due_amount"], "merchant_recorded",
                                       "customer:checkout", "TEST")
