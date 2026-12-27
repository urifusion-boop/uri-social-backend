"""The shop's switches for buying: pause checkout and buying on each chat app. Paying on delivery was taken away."""
from datetime import timedelta

import pytest

from app.agents.catalog.models import utcnow
from app.agents.checkout import chat_buttons, fees
from app.agents.checkout.router import settings_router
from app.agents.orders import service
from app.agents.orders.models import ORDERS
from tests.test_checkout import bank, chat, details, orders_env, place, start  # noqa: F401
from tests.test_checkout import env as checkout_env  # noqa: F401
from tests.test_orders import customer_got, item, stock_of
from tests.test_orders_scenarios import get, run


@pytest.fixture()
def env(checkout_env, monkeypatch):
    checkout_env.app.include_router(settings_router)
    monkeypatch.setattr(fees.settings, "URI_FEES_FROM", "2020-01-01")
    return checkout_env


def switch(env, **on):
    res = env.put("/checkout-settings/selling", json=on)
    assert res.status_code == 200, res.text
    return res.json()


def events(env, order_id):
    return [e["type"] for e in env.get(f"/orders/{order_id}/events").json()["events"]]


# ── the switches ─────────────────────────────────────────────────────────────

def test_only_the_switches_sent_change(env):
    got = env.get("/checkout-settings/selling").json()
    assert (got["buttons"], got["paused"], got["on_delivery"], got["channels_off"]) == (True, False, False, [])
    assert [c["key"] for c in got["channels"]] == ["whatsapp", "instagram", "facebook"] and all(c["on"] for c in got["channels"])
    switch(env, paused=True)
    got = switch(env, channels_off=["instagram", "instagram"])
    assert got["buttons"] and got["paused"] and got["channels_off"] == ["instagram"], "turning one on never turns another off"
    assert [c["on"] for c in got["channels"]] == [True, False, True]
    for bad in ({"paused": "yes"}, {"channels_off": ["tiktok"]}, {"channels_off": "instagram"}):
        assert env.put("/checkout-settings/selling", json=bad).status_code == 422


# ── pausing ──────────────────────────────────────────────────────────────────

def test_a_paused_shop_keeps_the_bag_and_is_told_once_when_someone_is_ready(env):
    bank(env)
    _, order, url = start(env, source_ref=chat(env))
    details(env, url)
    switch(env, paused=True)
    page = env.get(url).json()
    assert page["stopped"] == "paused" and page["lines"], "the bag is still there to see"
    for _ in range(2):
        res = place(env, url)
        assert res.status_code == 409 and res.json()["detail"]["reason"] == "stopped"
    assert get(env, order["id"])["status"] in ("draft", "awaiting_customer"), "nothing was held or confirmed"
    assert [t for t, _ in env.alerts] == ["A customer can't check out: ORD-00001"]
    switch(env, paused=False)
    assert place(env, url).json()["status"] == "confirmed"


def test_a_placed_order_can_still_be_paid_while_paused(env):
    bank(env)
    _, order, url = start(env)
    details(env, url)
    place(env, url)
    switch(env, paused=True)
    page = env.get(url).json()
    assert page["stopped"] == "" and page["pay"] is not None and page["pay"]["state"] != "shop_first", "what was agreed before the pause stands"


def test_buying_can_be_off_on_one_chat_app_only(env):
    switch(env, channels_off=["instagram"])
    _, _, ig = start(env, customer={"name": "Ada", "channel": "instagram"})
    _, _, wa = start(env, shoe=item(env, sku="W"), customer={"name": "Ada", "channel": "whatsapp"})
    assert env.get(ig).json()["stopped"] == "channel_off" and env.get(wa).json()["stopped"] == ""
    details(env, ig)
    assert place(env, ig).json()["detail"]["reason"] == "stopped"


def test_no_buy_buttons_where_nobody_can_buy(env):
    ig = {"workspace_id": "b1", "platform": "instagram"}
    wa = {"workspace_id": "b1", "platform": "whatsapp"}
    assert run(chat_buttons._shown(env.db, ig)) and run(chat_buttons._shown(env.db, wa))
    switch(env, channels_off=["instagram"])
    assert not run(chat_buttons._shown(env.db, ig)) and run(chat_buttons._shown(env.db, wa))
    switch(env, paused=True)
    assert not run(chat_buttons._shown(env.db, wa))
    switch(env, paused=False, buttons=False)
    assert not run(chat_buttons._shown(env.db, wa)) and not run(chat_buttons.switched_on(env.db, "b1"))


# ── pay on delivery ──────────────────────────────────────────────────────────

def placed(env, **over):
    shoe = item(env, sku=f"C{utcnow().timestamp()}", initial_quantity=3)
    _, order, url = start(env, shoe=shoe, source_ref=chat(env), **over)
    details(env, url)
    assert place(env, url).status_code == 200
    return shoe, order, url


def test_pay_on_delivery_cannot_be_turned_on(env):
    """Every payment goes through Squad, so the switch is gone: it reads off and turning it on is refused."""
    res = env.put("/checkout-settings/selling", json={"on_delivery": True})
    assert res.status_code == 422 and "Squad" in str(res.json()["detail"])
    run(env.db["checkout_chat_settings"].update_one({"_id": "b1"}, {"$set": {"on_delivery": True}}, upsert=True))
    assert env.get("/checkout-settings/selling").json()["on_delivery"] is False, "an old saved switch counts as off"
    assert switch(env, on_delivery=False)["on_delivery"] is False, "sending it off is fine"
    _, order, url = placed(env)
    assert env.get(url).json()["pay"]["on_delivery"] == ""
    res = env.post(f"{url}/pay-on-delivery")
    assert res.status_code == 410 and not get(env, order["id"]).get("pay_on_delivery")
    assert "pay_on_delivery" not in events(env, order["id"])


def test_an_order_that_chose_it_before_is_still_collected_and_counted(env):
    _, order, url = placed(env)
    run(env.db[ORDERS].update_one({"_id": order["id"]}, {"$set": {"pay_on_delivery": True, "payment_due_at": None}}))
    assert env.get(url).json()["pay"]["state"] == "on_delivery"
    assert env.post(f"/orders/{order['id']}/next-step", json={"status": "fulfilled"}).status_code == 409, "not delivered before it's paid"
    total = get(env, order["id"])["total"]
    assert env.post(f"/orders/{order['id']}/payments", json={"amount": total}).status_code == 200
    assert env.post(f"/orders/{order['id']}/next-step", json={"status": "fulfilled"}).status_code == 200
    customer_got(env, order["id"])
    assert get(env, order["id"])["status"] == "completed"
    line = run(env.db[fees.LEDGER].find_one({"_id": f"sale:{order['id']}"}))
    assert line and line["amount"] == 90_000, "2% of the items, as with any other sale"


@pytest.mark.payment_fee
def test_customers_pay_the_fees_unless_the_shop_says_otherwise(env):
    assert env.get("/checkout-settings/selling").json()["fees_on_customer"] is True
    assert switch(env, fees_on_customer=False)["fees_on_customer"] is False
