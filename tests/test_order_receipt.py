"""The customer, not the shop, says the order arrived."""
from datetime import timedelta

import pytest

from app.agents.catalog.models import utcnow
from app.agents.orders import notify, receipt, service
from app.agents.orders.models import ORDERS, OrderError
from tests.test_onebox_delivery import W, run, setup


async def delivered(db, order, actor="owner"):
    return await service.move_on(db, W, order["_id"], "fulfilled", actor)


def test_marked_delivered_waits_for_the_customer_and_their_yes_completes_it():
    async def go():
        db, order = await setup()
        done = await delivered(db, order)
        assert done["status"] == "in_progress" and done["fulfilment_status"] == "fulfilled"
        assert done["receipt"]["state"] == "waiting", "the shop's word alone doesn't complete it"
        key, text = notify.message_for("receipt_asked", done, {}, "owner")
        assert "marked delivered. Did you get it?" in text
        assert notify.message_for("fulfilment_updated", done, {"status": "fulfilled"}, "owner") == ("", ""), "no 'complete' message"
        assert [t for _, t in receipt.replies(done)] == ["I've received it", "Not received yet"]
        got = await receipt.confirm(db, done, receipt.BY_CUSTOMER, "customer")
        assert got["status"] == "completed" and got["receipt"]["by"] == "customer"
        assert (await receipt.confirm(db, got, receipt.BY_CUSTOMER, "customer"))["status"] == "completed", "a second tap is fine"
        assert "Thank you for confirming" in notify.message_for("receipt_confirmed", got, {"by": "customer"}, "customer")[1]
    run(go())


def test_not_received_opens_a_case_and_never_completes_by_itself():
    async def go():
        db, order = await setup()
        done = await delivered(db, order)
        out = await receipt.dispute(db, done, "The rider never came", "customer")
        assert out["receipt"]["state"] == "disputed" and out["receipt"]["note"] == "The rider never came" and out["status"] == "in_progress"
        later = utcnow() + timedelta(days=10)
        assert await receipt.sweep(db, later) == {"reminded": 0, "confirmed": 0}, "a disputed order is never confirmed by itself"
        again = await receipt.ask_again(db, out, "owner")
        assert again["receipt"]["state"] == "waiting" and again["receipt"]["asked_before"]["note"] == "The rider never came"
        assert (await receipt.confirm(db, again, receipt.BY_CUSTOMER, "customer"))["status"] == "completed"
        with pytest.raises(OrderError):
            await receipt.dispute(db, await service.get_order(db, W, order["_id"]), "", "customer")
    run(go())


def test_silence_gets_one_reminder_then_confirms_after_3_days():
    async def go():
        db, order = await setup()
        done = await delivered(db, order)
        at = done["receipt"]["asked_at"]
        assert await receipt.sweep(db, at + timedelta(hours=23)) == {"reminded": 0, "confirmed": 0}
        assert await receipt.sweep(db, at + timedelta(hours=25)) == {"reminded": 1, "confirmed": 0}
        assert await receipt.sweep(db, at + timedelta(hours=30)) == {"reminded": 0, "confirmed": 0}, "one reminder only"
        o = await service.get_order(db, W, order["_id"])
        assert "2 days" in notify.message_for("receipt_reminder", o, {}, "system")[1]
        assert await receipt.sweep(db, at + timedelta(days=3, minutes=1)) == {"reminded": 0, "confirmed": 1}
        o = await service.get_order(db, W, order["_id"])
        assert o["status"] == "completed" and o["receipt"]["by"] == "auto"
    run(go())


def test_a_chowdeck_delivery_is_confirmed_by_the_customers_code():
    async def go():
        db, order = await setup()
        done = await delivered(db, order, actor="chowdeck")
        assert done["status"] == "completed" and done["receipt"]["by"] == "code"
    run(go())


def test_the_order_page_answers_and_shows_where_it_stands():
    from app.agents.checkout import service as checkout

    async def go():
        db, order = await setup()
        done = await delivered(db, order)
        shown = receipt.view(done)
        assert shown["state"] == "waiting" and shown["auto_at"]
        out = await checkout.received(db, done["public_token"], False, "Not here yet")
        assert out["receipt"]["state"] == "disputed"
        out = await checkout.received(db, done["public_token"], True)
        assert out["status"] == "completed" and receipt.view(out)["state"] == "confirmed"
    run(go())


def test_buttons_in_the_chat_answer_for_that_chats_order_only():
    from bson import ObjectId
    from app.agents.checkout import chat_buttons

    async def go():
        db, order = await setup()
        done = await delivered(db, order)
        stranger = {"_id": ObjectId(), "workspace_id": W}
        tap = {"_id": ObjectId(), "button": f"uri:got:{done['_id']}"}
        assert await chat_buttons.handle(db, stranger, tap) is None, "another chat can't confirm it"
        mine = {"_id": ObjectId(done["source_ref"]), "workspace_id": W}
        assert (await chat_buttons.handle(db, mine, tap))["delivery"] == "handled"
        assert (await db[ORDERS].find_one({"_id": done["_id"]}))["status"] == "completed"
    run(go())
