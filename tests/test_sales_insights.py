"""Insights, sales from chats: each step from asking about an item to delivery, the apps buyers came from, and why the rest didn't pay."""
from datetime import timedelta

from bson import ObjectId

from app.agents.catalog.models import utcnow
from app.agents.inbox.entities import CONVERSATIONS
from app.agents.orders.models import ORDERS, PAYMENTS
from tests.test_checkout import bank, details, orders_env, place, start  # noqa: F401
from tests.test_checkout import env as checkout_env  # noqa: F401
from tests.test_checkout_payments import env as paid_env  # noqa: F401
from tests.test_orders import item
from tests.test_orders_scenarios import run
from tests.test_uri_fees import env  # noqa: F401


def look(env, days=30):
    res = env.get(f"/checkout-settings/insights?days={days}")
    assert res.status_code == 200, res.text
    return res.json()


def steps(got):
    return {s["key"]: s["count"] for s in got["steps"]}


def bag(env, chat, channel="whatsapp", price=45000):
    shoe = item(env, sku=f"I{utcnow().timestamp()}", price=price, initial_quantity=5)
    _, order, url = start(env, shoe=shoe, source_ref=chat, customer={"name": "Ada", "phone": "+234801", "channel": channel})
    return order["id"], url


def bought(env, chat, channel="whatsapp"):
    oid, url = bag(env, chat, channel)
    details(env, url)
    total = place(env, url).json()["total"]
    assert env.post(f"/orders/{oid}/payments", json={"amount": total}).status_code == 200
    return oid, url


def test_each_step_follows_the_bags_started_in_the_period(env):
    a, _ = bought(env, "c1")
    bought(env, "c2", "instagram")
    _, url = bag(env, "c3")
    env.get(url)                                             # opened, never paid
    bag(env, "c4")                                           # never opened
    run(env.db[CONVERSATIONS].insert_one({"_id": ObjectId(), "workspace_id": "b1", "last_activity_at": utcnow(), "item_shown_at": utcnow()}))
    run(env.db[CONVERSATIONS].insert_one({"_id": ObjectId(), "workspace_id": "b1", "last_activity_at": utcnow(), "lead_stage": "new"}))
    run(env.db[CONVERSATIONS].insert_one({"_id": ObjectId(), "workspace_id": "b1", "last_activity_at": utcnow()}))       # just chatting
    run(env.db[ORDERS].update_one({"_id": a}, {"$set": {"status": "completed"}}))
    got = look(env)
    assert steps(got) == {"asked": 6, "bag": 4, "opened": 3, "paid": 2, "delivered": 1}
    assert got["channels"] == [{"channel": "instagram", "orders": 1}, {"channel": "whatsapp", "orders": 1}]
    t = got["total"]
    assert t["paid_orders"] == 2 and t["sales"] == 9_000_000 and t["uri_fees"] == 180_000 and t["you_got"] == 9_000_000 - 180_000


def test_opening_the_order_page_is_written_once(env):
    oid, url = bag(env, "c1")
    env.get(url)
    first = run(env.db[ORDERS].find_one({"_id": oid}))["opened_at"]
    env.get(url)
    assert run(env.db[ORDERS].find_one({"_id": oid}))["opened_at"] == first


def test_why_people_didnt_pay(env):
    old = utcnow() - timedelta(days=2)
    left, _ = bag(env, "c1")
    run(env.db[ORDERS].update_one({"_id": left}, {"$set": {"updated_at": old}}))
    gone, _ = bag(env, "c2")
    run(env.db[ORDERS].update_one({"_id": gone}, {"$set": {"status": "expired"}}))
    failed, _ = bag(env, "c3")
    run(env.db[PAYMENTS].insert_one({"_id": "pf", "business_id": "b1", "order_id": failed, "status": "failed", "amount": 1}))
    paused, _ = bag(env, "c4")
    run(env.db[ORDERS].update_one({"_id": paused}, {"$set": {"stopped_told_at": utcnow()}}))
    cancelled, _ = bag(env, "c5")
    run(env.db[ORDERS].update_one({"_id": cancelled}, {"$set": {"status": "cancelled"}}))
    bag(env, "c6")                                           # still deciding
    assert look(env)["why"] == {"left": 2, "failed": 1, "cancelled": 1, "paused": 1, "waiting": 1}


def test_refunds_payment_fees_and_test_orders(env):
    oid, _ = bought(env, "c1")
    run(env.db[PAYMENTS].update_one({"order_id": oid, "status": "paid"}, {"$set": {"provider_fee": 54_000}}))
    r = env.post(f"/orders/{oid}/refund-requests", json={"amount": 500_000, "reason": "x"}).json()
    env.post(f"/orders/{oid}/refunds/{r['id']}/complete", json={})
    test, _ = bought(env, "c2")
    run(env.db[ORDERS].update_one({"_id": test}, {"$set": {"test": True}}))
    t = look(env)["total"]
    assert t["paid_orders"] == 1 and t["refunded_orders"] == 1 and t["sales"] == 4_000_000
    assert t["payment_fees"] == 54_000 and t["uri_fees"] == 80_000 and t["you_got"] == 4_000_000 - 54_000 - 80_000


def test_the_period_is_respected_and_checked(env):
    oid, _ = bought(env, "c1")
    run(env.db[ORDERS].update_one({"_id": oid}, {"$set": {"created_at": utcnow() - timedelta(days=10)}}))
    assert steps(look(env, 7))["paid"] == 0 and steps(look(env, 30))["paid"] == 1
    assert env.get("/checkout-settings/insights?days=12").status_code == 422


def test_staff_cannot_look(env, monkeypatch):
    from app.services.AgencyService import AgencyService

    async def no(*a):
        return False
    monkeypatch.setattr(AgencyService, "is_agency_admin", no)
    env.who["agency_id"] = "a1"
    assert env.get("/checkout-settings/insights").status_code == 403
