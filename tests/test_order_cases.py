"""Compliance: one list of every cancel, return, refund, "not received" and failed delivery."""
from datetime import datetime, timedelta

from app.agents.orders import cases, receipt, returns, service
from app.agents.orders.models import ORDERS
from tests.test_onebox_delivery import W, run, setup


async def listed(db, **kw):
    return await cases.list_cases(db, W, **kw)


def test_nothing_wrong_means_no_cases():
    async def go():
        db, _ = await setup()
        out = await listed(db)
        assert out["cases"] == [] and out["counts"] == {"needs_action": 0, "in_progress": 0, "closed": 0}
    run(go())


def test_cancel_request_needs_action_then_closes_with_refund_owed_until_refunded():
    async def go():
        db, order = await setup()
        await db[ORDERS].update_one({"_id": order["_id"]}, {"$set": {"cancel_request": {
            "status": "asked", "reason": "I changed my mind", "at": datetime(2026, 12, 20)}}})
        (c,) = (await listed(db))["cases"]
        assert (c["type"], c["state"], c["actions"]) == ("cancel", "needs_action", ["cancel", "keep"])
        assert c["reason"] == "I changed my mind" and c["customer_name"] == "Ada" and c["conversation_id"]
        await service.cancel(db, W, order["_id"], "Customer asked", "owner", "customer")
        (c,) = (await listed(db))["cases"]
        assert c["state"] == "needs_action" and c["actions"] == ["refund"] and c["amount"] == order["total"], "paid, so a refund is owed"
        await service.request_refund(db, W, order["_id"], order["total"], "Cancelled", "owner")
        rows = (await listed(db))["cases"]
        assert {(r["type"], r["state"]) for r in rows} == {("cancel", "closed"), ("refund", "in_progress")}
        refund = next(r for r in rows if r["type"] == "refund")
        assert refund["actions"] == ["refund_sent"]
        await service.complete_refund(db, W, order["_id"], refund["ref"], "REF1", "owner")
        assert {r["state"] for r in (await listed(db))["cases"]} == {"closed"}
    run(go())


def test_kept_order_is_closed():
    async def go():
        db, order = await setup()
        await db[ORDERS].update_one({"_id": order["_id"]}, {"$set": {"cancel_request": {
            "status": "asked", "reason": "Too slow", "at": datetime(2026, 12, 20)}}})
        await service.keep(db, W, order["_id"], "It's on its way", "owner")
        (c,) = (await listed(db))["cases"]
        assert (c["state"], c["title"], c["note"]) == ("closed", "You kept the order", "It's on its way")
    run(go())


def test_not_received_waiting_disputed_and_arrived():
    async def go():
        db, order = await setup()
        done = await service.move_on(db, W, order["_id"], "fulfilled", "owner")
        (c,) = (await listed(db))["cases"]
        assert (c["type"], c["state"]) == ("not_received", "in_progress") and c["due_at"] == done["receipt"]["asked_at"] + receipt.AUTO_AFTER
        out = await receipt.dispute(db, done, "Rider never came", "customer")
        (c,) = (await listed(db, state="needs_action"))["cases"]
        assert c["note"] == "Rider never came" and c["actions"] == ["ask_again", "refund"]
        again = await receipt.ask_again(db, out, "owner")
        (c,) = (await listed(db))["cases"]
        assert c["state"] == "in_progress" and c["title"] == "Asked the customer again" and c["note"] == "Rider never came"
        await receipt.confirm(db, again, receipt.BY_CUSTOMER, "customer")
        (c,) = (await listed(db))["cases"]
        assert (c["state"], c["title"]) == ("closed", "Arrived after all")
    run(go())


def test_return_moves_from_needs_action_to_closed_with_its_photos():
    async def go():
        db, order = await setup()
        done = await service.move_on(db, W, order["_id"], "fulfilled", "owner")
        await receipt.confirm(db, done, receipt.BY_CUSTOMER, "customer")
        line = order["lines"][0]["id"]
        ret = await returns.request_return(db, W, order["_id"], line, 1, "Too small", "customer",
                                           {"wants": "exchange", "photos": ["https://img.example/a.jpg"]})
        (c,) = (await listed(db, kind="return"))["cases"]
        assert c["state"] == "needs_action" and c["actions"] == ["approve_return", "reject_return"]
        assert c["photos"] == ["https://img.example/a.jpg"] and "Too small" in c["reason"] and "exchange" in c["reason"]
        await returns.decide(db, W, ret["_id"], True, "", "owner")
        assert (await listed(db, kind="return"))["cases"][0]["actions"] == ["receive_return"]
        await returns.receive(db, W, ret["_id"], "owner")
        assert (await listed(db, kind="return"))["cases"][0]["actions"] == ["resolve_return", "refund"]
        await returns.resolve(db, W, ret["_id"], "restock", "owner")
        (c,) = (await listed(db, kind="return"))["cases"]
        assert c["state"] == "closed" and c["title"] == "Return finished, back on sale"
    run(go())


def test_refund_waiting_for_approval_needs_action_and_search_works():
    async def go():
        db, order = await setup()
        await service.request_refund(db, W, order["_id"], 1000, "Scratched", "staff", asking=True)
        out = await listed(db)
        (c,) = out["cases"]
        assert c["state"] == "needs_action" and c["actions"] == ["approve_refund", "decline_refund"]
        assert out["by_type"]["refund"] == 1 and out["counts"]["needs_action"] == 1
        assert (await listed(db, q="ada"))["cases"] and not (await listed(db, q="nobody"))["cases"]
        assert (await listed(db, q=order["order_number"].lower()))["cases"]
    run(go())


def test_failed_delivery_needs_action_and_old_closed_cases_drop_off():
    async def go():
        db, order = await setup()
        lines = order["lines"]
        lines[0]["fulfilment_status"] = "delivery_failed"
        await db[ORDERS].update_one({"_id": order["_id"]}, {"$set": {"lines": lines}})
        (c,) = (await listed(db))["cases"]
        assert (c["type"], c["state"]) == ("delivery_failed", "needs_action")
        db2, o2 = await setup()
        old = datetime.utcnow() - timedelta(days=200)
        await db2[ORDERS].update_one({"_id": o2["_id"]}, {"$set": {"cancel_request": {"status": "declined", "reason": "x", "at": old}}})
        assert (await listed(db2))["cases"] == [], "closed long ago"
    run(go())
