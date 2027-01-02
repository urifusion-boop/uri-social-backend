"""A reminder about a bag left behind, pickup times, and the shop's own test order."""
from datetime import datetime, timedelta

import pytest
from bson import ObjectId

from app.agents.catalog.models import utcnow
from app.agents.checkout import chat_buttons, fees, pickup, reminders
from app.agents.inbox import business
from app.agents.inbox.entities import CONVERSATIONS
from app.agents.orders.models import ORDERS
from tests.test_checkout import bank, details, orders_env, place, start  # noqa: F401
from tests.test_checkout import env as checkout_env  # noqa: F401
from tests.test_orders import item, stock_of
from tests.test_orders_scenarios import get, run
from tests.test_selling_switches import env, switch  # noqa: F401

HOURS = {"days": [0, 1, 2, 3, 4, 5], "from": "09:00", "to": "18:00"}
MONDAY_10AM_LAGOS = datetime(2026, 12, 21, 9, 0)            # UTC


# ── pickup times ─────────────────────────────────────────────────────────────

def test_times_start_an_hour_from_now_every_two_hours_in_the_shops_clock():
    got = pickup.slots(HOURS, MONDAY_10AM_LAGOS)
    assert [s["label"] for s in got[:6]] == ["Today 11am", "Today 1pm", "Today 3pm", "Today 5pm", "Tomorrow 9am", "Tomorrow 11am"]
    assert got[0]["at"] == "2026-12-21T10:00:00Z" and len(got) == pickup.MOST
    saturday = pickup.slots(HOURS, datetime(2026, 12, 26, 17, 0))     # 6pm Saturday: closed, and Sunday is off
    assert saturday[0]["label"] == "Mon 9am"
    assert pickup.slots({**HOURS, "days": []}, MONDAY_10AM_LAGOS) == []


def test_a_time_still_counts_if_the_page_was_open_a_while():
    first = pickup.slots(HOURS, MONDAY_10AM_LAGOS)[0]["at"]
    assert pickup.chosen(HOURS, first, MONDAY_10AM_LAGOS + timedelta(minutes=20))
    assert pickup.chosen(HOURS, first, MONDAY_10AM_LAGOS + timedelta(hours=2)) is None
    assert pickup.chosen(HOURS, "2026-12-21T10:30:00Z", MONDAY_10AM_LAGOS) is None


def test_the_shop_sets_its_hours(env):
    assert env.get("/checkout-settings/pickup-hours").json()["days"] == []
    got = env.put("/checkout-settings/pickup-hours", json=HOURS).json()
    assert got["days"] == HOURS["days"] and got["from"] == "09:00"
    for bad in ({**HOURS, "days": [7]}, {**HOURS, "from": "18:00", "to": "09:00"}, {**HOURS, "to": "9pm"}):
        assert env.put("/checkout-settings/pickup-hours", json=bad).status_code == 422


def test_a_customer_picking_up_chooses_when_they_will_come(env):
    run(business.save(env.db, "b1", {"delivery": {"pickup": "18 Herbert Macaulay Way, Yaba"}}))
    env.put("/checkout-settings/pickup-hours", json={**HOURS, "days": list(range(7))})
    _, order, url = start(env)
    times = next(o for o in env.get(url).json()["delivery_options"] if o["method"] == "pickup")["times"]
    assert times
    res = env.put(f"{url}/details", json={"name": "Ada Obi", "phone": "0803 555 0142", "method": "pickup"})
    assert res.status_code == 422 and "pickup_at" in res.json()["detail"]["fields"]
    got = details(env, url, method="pickup", address="", pickup_at=times[1]["at"])
    assert got["delivery"]["pickup_label"] == times[1]["label"]
    assert get(env, order["id"])["delivery"]["pickup_at"].startswith(times[1]["at"][:16])
    details(env, url)                                               # delivery: no time needed
    assert "pickup_at" not in get(env, order["id"])["delivery"]


# ── the bag reminder ─────────────────────────────────────────────────────────

@pytest.fixture()
def said(monkeypatch):
    out = []

    async def say(db, conv, text, key, extras, transport):
        out.append((text, key, extras))
        return {"status": "button"}
    monkeypatch.setattr(chat_buttons, "_say", say)
    return out


def left_bag(env, hours=4, window=True, platform="whatsapp"):
    cid, ago = ObjectId(), utcnow() - timedelta(hours=hours)
    run(env.db[CONVERSATIONS].insert_one({"_id": cid, "workspace_id": "b1", "platform": platform, "kind": "dm", "display_name": "Ada",
                                          "last_activity_at": ago,
                                          "reply_window_expires_at": utcnow() + timedelta(hours=10 if window else -1)}))
    _, order, _ = start(env, shoe=item(env, sku=f"B{cid}"), source_ref=str(cid), customer={"name": "Ada Obi", "channel": platform})
    run(env.db[ORDERS].update_one({"_id": order["id"]}, {"$set": {"updated_at": ago}}))
    return order


def test_one_reminder_three_hours_after_the_customer_went_quiet(env, said):
    order = left_bag(env)
    # On by default (the shop can turn it off): one reminder goes, and never a second.
    assert run(reminders.sweep(env.db)) == 1 and run(reminders.sweep(env.db)) == 0, "on by default, never twice"
    text, key, extras = said[0]
    assert text.startswith("Your Air Max is still in your bag, Ada. Want to finish your order?") and "/order/?t=" in text
    assert extras == {"link_label": "Finish checking out"} and key == f"bag:{order['id']}"
    assert "—" not in text
    # A shop that switches it off gets no reminder on a fresh bag.
    left_bag(env)
    switch(env, bag_reminder=False)
    assert run(reminders.sweep(env.db)) == 0, "off when the shop turns it off"


def test_no_reminder_mid_chat_after_a_day_outside_the_window_or_while_paused(env, said):
    switch(env, bag_reminder=True)
    left_bag(env, hours=1)                                          # still talking
    left_bag(env, hours=30)                                         # too old
    left_bag(env, window=False)                                     # WhatsApp won't take it
    run(reminders.sweep(env.db))
    assert said == []
    switch(env, paused=True)
    left_bag(env)
    run(reminders.sweep(env.db))
    assert said == []


# ── a test order ─────────────────────────────────────────────────────────────

def test_a_test_order_needs_something_to_buy(env):
    assert env.post("/checkout-settings/test-order").status_code == 409


def test_a_test_order_goes_all_the_way_and_nothing_real_happens(env):
    bank(env)
    shoe = item(env, initial_quantity=3)
    made = env.post("/checkout-settings/test-order").json()
    assert "/order/?t=" in made["url"]
    url = f"/checkout/{made['url'].split('t=')[1]}"
    page = env.get(url).json()
    assert page["test"] and page["lines"][0]["name"] == "Air Max"
    details(env, url)
    placed = place(env, url).json()
    assert placed["status"] == "confirmed" and placed["pay"]["state"] == "test" and not placed["pay"]["methods"]
    assert stock_of(env, shoe["id"])["available"] == 3, "no stock held"
    paid = env.post(f"{url}/test-pay").json()
    assert paid["payment_status"] == "paid"
    assert env.post(f"/orders/{made['id']}/next-step", json={"status": "fulfilled"}).status_code == 200
    assert stock_of(env, shoe["id"])["on_hand"] == 3, "nothing left the shelf"
    assert not run(env.db[fees.LEDGER].find_one({"_id": f"sale:{made['id']}"})), "no Uri fee"
    steps = {i["key"]: i["done"] for i in run(business.checklist(env.db, "b1"))["items"]}
    assert steps["test_order"]


def test_a_real_order_cannot_be_paid_the_test_way(env):
    _, order, url = start(env)
    details(env, url)
    place(env, url)
    assert env.post(f"{url}/test-pay").status_code == 403 and get(env, order["id"])["paid_amount"] == 0


def test_no_rider_for_a_test_order(env):
    from app.agents.delivery import service as delivery
    from app.agents.delivery.models import DeliveryError
    from tests.test_onebox_delivery import FakeRelay
    item(env)
    made = env.post("/checkout-settings/test-order").json()
    url = f"/checkout/{made['url'].split('t=')[1]}"
    details(env, url)
    place(env, url)
    run(delivery.save_settings(env.db, "b1", {"enabled": True, "pickup_address": "7 Oba", "pickup_name": "T", "pickup_phone": "08012345678"}))
    with pytest.raises(DeliveryError) as e:
        run(delivery.book(env.db, "b1", made["id"], "u1", FakeRelay()))
    assert e.value.reason == "test_order"
