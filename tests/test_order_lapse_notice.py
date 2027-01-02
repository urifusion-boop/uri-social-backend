"""An unpaid order that runs out of time: the customer hears about it only if someone asked them to pay."""
import asyncio
from datetime import datetime, timedelta

from bson import ObjectId
from mongomock_motor import AsyncMongoMockClient

from app.agents.inbox.entities import CONVERSATIONS, MESSAGES
from app.agents.inbox.labels import AGENT_ACTOR, PHONE_ACTOR
from app.agents.orders import notify
from app.agents.orders.models import ORDERS, PAYMENTS

W = "w1"
LAPSED = {"reason": "Payment window ended", "requested_by": "system"}


def run(c):
    return asyncio.run(c)


async def setup():
    db = AsyncMongoMockClient()["t"]
    conv = {"_id": ObjectId(), "workspace_id": W, "platform": "whatsapp", "needs_human": False}
    await db[CONVERSATIONS].insert_one(conv)
    confirmed = datetime(2026, 12, 10, 14, 56)
    order = {"_id": "o1", "business_id": W, "order_number": "ORD-00001", "currency": "NGN", "total": 7_500_000,
             "paid_amount": 0, "due_amount": 7_500_000, "status": "expired", "source": "onebox", "source_ref": str(conv["_id"]),
             "customer": {"channel": "whatsapp"}, "confirmed_at": confirmed, "created_at": confirmed - timedelta(minutes=1)}
    await db[ORDERS].insert_one(order)
    return db, conv, order, confirmed


async def said(db, conv, actor, at, **extra):
    await db[MESSAGES].insert_one({"workspace_id": W, "conversation_id": str(conv["_id"]), "direction": "outbound",
                                   "text": "x", "actor_id": actor, "received_at": at, **extra})


def test_nobody_asked_them_to_pay_so_the_customer_is_not_told_and_the_team_is():
    async def go():
        db, conv, order, at = await setup()
        await said(db, conv, AGENT_ACTOR, at + timedelta(seconds=10))             # Jane's "confirmed" reply
        await said(db, conv, PHONE_ACTOR, at + timedelta(hours=1), automatic=True)  # the phone app's auto-greeting
        await said(db, conv, "u1", at - timedelta(hours=1))                          # a team reply before the order
        assert await notify._asked_to_pay(db, order) is False
        assert await notify.maybe(db, "o1", "cancelled", "system", LAPSED) is None
        c = await db[CONVERSATIONS].find_one({"_id": conv["_id"]})
        assert c["needs_human"] is True and "ORD-00001" in c["handoff_reason"] and "never sent payment details" in c["handoff_reason"]
    run(go())


def test_a_team_reply_or_a_payment_request_after_the_yes_means_they_were_asked():
    async def go():
        db, conv, order, at = await setup()
        await said(db, conv, "u1", at + timedelta(hours=2))
        assert await notify._asked_to_pay(db, order) is True
        db2, conv2, order2, at2 = await setup()
        await said(db2, conv2, PHONE_ACTOR, at2 + timedelta(hours=2))                # typed on the phone
        assert await notify._asked_to_pay(db2, order2) is True
        db3, _, order3, _ = await setup()
        await db3[PAYMENTS].insert_one({"_id": "p1", "order_id": "o1"})
        assert await notify._asked_to_pay(db3, order3) is True
    run(go())


def test_the_lapse_notice_says_why_and_how_to_carry_on():
    order = {"order_number": "ORD-7", "currency": "NGN", "paid_amount": 0, "total": 100}
    _, text = notify.message_for("cancelled", order, LAPSED, "system", asked_to_pay=True)
    assert "payment wasn't received in time" in text and "reply here" in text
    assert notify.message_for("cancelled", order, LAPSED, "system", asked_to_pay=False) == ("", "")
    # A cancellation by the shop/team is unchanged.
    assert notify.message_for("cancelled", order, {"requested_by": "merchant"}, "u1")[1] == "Order ORD-7 has been cancelled."
    # A customer who cancels from the order page now gets a chat confirmation + an offer to start again.
    customer = notify.message_for("cancelled", order, {"requested_by": "customer"}, "jane")[1]
    assert "ORD-7 has been cancelled" in customer and "start a new order" in customer.lower()
    paid = {**order, "paid_amount": 50}
    assert "refund" in notify.message_for("cancelled", paid, LAPSED, "system", asked_to_pay=False)[1]


def test_the_confirmation_lists_each_item_not_just_a_total():
    order = {"order_number": "ORD-9", "currency": "NGN", "total": 1_200_000, "public_token": "tok",
             "lines": [{"quantity": 2, "line_total": 1_200_000, "snapshot": {"name": "Dev Cap", "variant": "khaki"}},
                       {"quantity": 1, "line_total": 600_000, "snapshot": {"name": "Logo Tee", "variant": ""}}]}
    _, text = notify.message_for("confirmed", order, {}, "customer:checkout")
    assert "ORD-9 is in" in text
    assert "2× Dev Cap (khaki) — ₦12,000" in text and "1× Logo Tee — ₦6,000" in text
    assert "Total ₦12,000" in text
