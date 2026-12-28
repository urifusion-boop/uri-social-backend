"""Money that arrives after an order closed: back on if it's all still there, a refund and a word to the customer if not."""
from datetime import timedelta

import pytest

from app.agents.catalog.models import utcnow
from app.agents.orders import service
from app.agents.orders.models import ORDERS
from app.agents.orders.notify import NOTIFICATIONS
from tests.test_checkout import bank, details, orders_env, place, start  # noqa: F401
from tests.test_checkout import env as checkout_env  # noqa: F401
from tests.test_checkout_payments import env, online, pay, ref_of  # noqa: F401
from tests.test_orders import item, stock_of
from tests.test_orders_scenarios import get, run


@pytest.fixture(autouse=True)
def team(env, monkeypatch):
    """Team alerts go to an order's chat; these orders have none, so catch what would be said."""
    async def tell(db, order, title, text):
        env.alerts.append((title, text))
    monkeypatch.setattr("app.agents.checkout.service._tell_team", tell)


def placed(env, qty=1, stock=1):
    online(env)
    shoe = item(env, sku=f"L{utcnow().timestamp()}", initial_quantity=stock)
    _, order, url = start(env, qty=qty, shoe=shoe)
    details(env, url)
    place(env, url)
    return shoe, order["id"], url


def lapse(env, oid):
    run(env.db[ORDERS].update_one({"_id": oid}, {"$set": {"payment_due_at": utcnow() - timedelta(hours=2)}}))
    assert run(service.expire_due(env.db, now=utcnow() + timedelta(hours=1))) == 1
    assert get(env, oid)["status"] == "expired"


def squad_pays(env, ref):
    env.squad.pages[ref]["transaction_status"] = "Success"
    env.post("/checkout/webhooks/squad", json={"TransactionRef": ref})


def told(env, oid):
    return [n["text"] for n in run(env.db[NOTIFICATIONS].find({"order_id": oid, "kind": "paid_late"}).to_list(10))]


def test_paid_late_while_still_in_stock_goes_ahead(env):
    shoe, oid, url = placed(env)
    ref = ref_of(env, pay(env, url, "card").json())
    lapse(env, oid)
    assert stock_of(env, shoe["id"])["available"] == 1, "the hold was let go"
    squad_pays(env, ref)
    order = get(env, oid)
    assert order["status"] == "confirmed" and order["payment_status"] == "paid" and not order["refund_due"]
    assert order["late_payment"]["outcome"] == "reopened" and order["uri_fee"] == 90_000
    assert stock_of(env, shoe["id"])["on_hand"] == 0, "it is sold again"
    assert "your order is going ahead" in told(env, oid)[0]
    assert any("back on" in text for _, text in env.alerts)
    squad_pays(env, ref)                                     # the webhook again changes nothing
    assert get(env, oid)["paid_amount"] == 4_500_000 and len(told(env, oid)) == 1


def test_paid_late_after_it_sold_out_stays_closed_and_the_customer_is_told(env):
    shoe, oid, url = placed(env)
    ref = ref_of(env, pay(env, url, "card").json())
    lapse(env, oid)
    _, made, other_url = start(env, shoe=shoe)                 # someone else buys the last one
    other = made["id"]
    details(env, other_url)
    total = place(env, other_url).json()["total"]
    assert env.post(f"/orders/{other}/payments", json={"amount": total}).status_code == 200
    squad_pays(env, ref)
    order = get(env, oid)
    assert order["status"] == "expired" and order["refund_due"] and order["paid_amount"] == 4_500_000
    assert order["late_payment"]["outcome"] == "sold_out"
    assert {"line_id": "", "reason": "paid_late_sold_out"} in order["exception_flags"]
    assert "Air Max has sold out since" in told(env, oid)[0] and "send your money back" in told(env, oid)[0]
    assert any("Air Max has sold out since" in text for _, text in env.alerts)
    assert order["uri_fee"] == 0
    assert stock_of(env, shoe["id"])["on_hand"] == 0 and get(env, other)["payment_status"] == "paid"


def test_a_cancelled_order_is_never_reopened(env):
    _, oid, url = placed(env, stock=3)
    ref = ref_of(env, pay(env, url, "card").json())
    env.post(f"/orders/{oid}/cancel", json={"reason": "Customer changed their mind"})
    squad_pays(env, ref)
    order = get(env, oid)
    assert order["status"] == "cancelled" and order["refund_due"] and order["late_payment"]["outcome"] == "closed"
    assert "already closed" in told(env, oid)[0]


def test_a_late_part_payment_is_owed_back_not_reopened(env):
    _, oid, url = placed(env, stock=3)
    ref = ref_of(env, pay(env, url, "card").json())
    lapse(env, oid)
    env.squad.pages[ref]["transaction_amount"] = 2_000_000
    squad_pays(env, ref)
    order = get(env, oid)
    assert order["status"] == "expired" and order["late_payment"]["outcome"] == "closed" and order["refund_due"]
