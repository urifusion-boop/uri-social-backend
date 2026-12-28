"""The shop's switches for buying: pause checkout, buying on each chat app, and paying on delivery."""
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
    assert page["stopped"] == "" and page["pay"]["methods"], "what was agreed before the pause stands"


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


def test_pay_on_delivery_is_only_offered_when_the_shop_allows_it(env):
    _, order, url = placed(env)
    assert env.get(url).json()["pay"]["on_delivery"] == "" and env.post(f"{url}/pay-on-delivery").status_code == 409
    switch(env, on_delivery=True)
    pay = env.get(url).json()["pay"]
    assert pay["state"] == "ready" and pay["on_delivery"] == "delivery", "it's a way to pay even with no bank details saved"


def test_choosing_it_keeps_the_items_for_the_customer_and_the_order_never_lapses(env):
    switch(env, on_delivery=True)
    shoe, order, url = placed(env)
    got = env.post(f"{url}/pay-on-delivery").json()
    assert got["pay"]["state"] == "on_delivery" and got["status"] == "confirmed"
    assert env.post(f"{url}/pay-on-delivery").status_code == 200, "a second tap is fine"
    full = get(env, order["id"])
    assert full["pay_on_delivery"] and full["payment_due_at"] is None and full["paid_amount"] == 0
    assert stock_of(env, shoe["id"])["on_hand"] == 2, "sold from stock, so nobody else can buy it"
    assert events(env, order["id"]).count("pay_on_delivery") == 1
    assert any("Pay on delivery" in t for t, _ in env.alerts), "the team is told to collect the money"
    run(service.expire_due(env.db, "b1", utcnow() + timedelta(days=30)))
    assert get(env, order["id"])["status"] == "confirmed"


def test_the_shop_records_the_money_before_it_is_delivered_and_uri_counts_the_sale(env):
    switch(env, on_delivery=True)
    _, order, url = placed(env)
    env.post(f"{url}/pay-on-delivery")
    assert env.post(f"/orders/{order['id']}/next-step", json={"status": "fulfilled"}).status_code == 409, "not delivered before it's paid"
    total = get(env, order["id"])["total"]
    assert env.post(f"/orders/{order['id']}/payments", json={"amount": total}).status_code == 200
    assert env.post(f"/orders/{order['id']}/next-step", json={"status": "fulfilled"}).status_code == 200
    customer_got(env, order["id"])
    assert get(env, order["id"])["status"] == "completed"
    line = run(env.db[fees.LEDGER].find_one({"_id": f"sale:{order['id']}"}))
    assert line and line["amount"] == 90_000, "2% of the items, as with any other sale"


def test_cancelling_it_puts_the_stock_back(env):
    switch(env, on_delivery=True)
    shoe, order, url = placed(env)
    env.post(f"{url}/pay-on-delivery")
    env.post(f"/orders/{order['id']}/cancel", json={"reason": "No answer"})
    assert stock_of(env, shoe["id"])["on_hand"] == 3


def test_never_for_services_or_while_the_shop_owes_uri(env, monkeypatch):
    switch(env, on_delivery=True)
    guide = item(env, name="Guide", sku="G", item_type="digital", availability_type="unlimited", initial_quantity=None)
    _, _, url = start(env, shoe=guide)
    details(env, url, method="", address="")
    place(env, url)
    assert env.get(url).json()["pay"]["on_delivery"] == ""
    _, _, url = placed(env)

    async def owes(db, business_id):
        return True
    monkeypatch.setattr(fees, "behind", owes)
    assert env.get(url).json()["pay"]["on_delivery"] == "" and env.post(f"{url}/pay-on-delivery").status_code == 409


def test_paying_when_collecting_a_pickup(env):
    from app.agents.inbox import business
    run(business.save(env.db, "b1", {"delivery": {"pickup": "18 Herbert Macaulay Way"}}))
    switch(env, on_delivery=True)
    shoe = item(env, sku="P")
    _, order, url = start(env, shoe=shoe)
    details(env, url, method="pickup", address="")
    place(env, url)
    assert env.get(url).json()["pay"]["on_delivery"] == "pickup"
    assert env.post(f"{url}/pay-on-delivery").json()["pay"]["state"] == "on_delivery"


@pytest.mark.payment_fee
def test_paying_on_delivery_takes_squads_part_of_the_fee_off(env):
    switch(env, on_delivery=True)
    got = env.get("/checkout-settings/selling").json()
    assert got["fees_on_customer"] is True, "customers pay the fees unless the shop says otherwise"
    _, order, url = placed(env)
    before = get(env, order["id"])
    assert before["payment_fee"] > 0 and before["total"] == before["subtotal"] + before["fees_total"] + before["payment_fee"]
    env.post(f"{url}/pay-on-delivery")
    after = get(env, order["id"])
    items = before["subtotal"] - before["discount_total"]
    assert after["payment_fee"] == min(items * 2 // 100, 200_000) // 100 * 100 + (100 if min(items * 2 // 100, 200_000) % 100 else 0), \
        "only Uri's part is left: cash at the door doesn't go through Squad"
    assert after["total"] == after["due_amount"] == before["total"] - before["payment_fee"] + after["payment_fee"]
    assert switch(env, fees_on_customer=False)["fees_on_customer"] is False
