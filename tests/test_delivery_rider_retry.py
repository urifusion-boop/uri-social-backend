"""A rider that couldn't be booked: the shop is told why, a top-up books it within seconds, and the customer's page
shows a booked rider as its own step."""
from datetime import timedelta

import pytest

from app.agents.catalog.models import utcnow
from app.agents.delivery import auto, balance, service
from app.agents.delivery.chowdeck import ChowdeckError
from app.agents.delivery.models import JOBS
from app.agents.orders import progress
from app.agents.orders.models import ORDERS
from tests.test_delivery_rider_control import PICKUP, RiderRelay
from tests.test_onebox_delivery import FakeRelay, W, run, setup


@pytest.fixture(autouse=True)
def chowdeck_on(monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "CHOWDECK_API_KEY", "test", raising=False)
    rang = []

    async def tell(db, order, title, text):
        rang.append((title, text))
    monkeypatch.setattr(auto, "_tell", tell)
    return rang


async def _short_of_money():
    db, order = await setup(top_up=0)
    await service.save_settings(db, W, {**PICKUP, "packing_minutes": 0, "only_when_open": False})
    return db, order


# ── a top-up books it straight away ──────────────────────────────────────────

def test_a_top_up_books_the_waiting_rider_on_the_next_quick_check_not_in_half_an_hour():
    async def go():
        db, order = await _short_of_money()
        relay, now = FakeRelay(), utcnow()
        assert await auto.sweep(db, relay, now) == {"low_balance": 1}
        assert await auto.sweep(db, relay, now + timedelta(seconds=15)) == {}, "waits for the money, not every 15 seconds"
        await balance.credit(db, W, 500000, "topup", "squad-1")
        assert await auto.sweep(db, relay, now + timedelta(seconds=30)) == {"booked": 1}
    run(go())


def test_a_top_up_leaves_orders_waiting_for_something_else_alone():
    async def go():
        db, order = await _short_of_money()
        await db[ORDERS].update_one({"_id": order["_id"]}, {"$set": {"auto_rider.told": "no_phone", "auto_rider.state": "waiting",
                                                                    "auto_rider.next_at": utcnow() + timedelta(minutes=2)}})
        assert await auto.balance_added(db, W) == 0
        assert (await db[ORDERS].find_one({"_id": order["_id"]}))["auto_rider"]["next_at"]
    run(go())


def test_a_refund_back_into_the_balance_does_not_count_as_a_top_up():
    async def go():
        db, order = await _short_of_money()
        await auto.sweep(db, FakeRelay(), utcnow())
        await balance.credit(db, W, 100, "refund", "refund:x", order["_id"])
        assert (await db[ORDERS].find_one({"_id": order["_id"]}))["auto_rider"].get("next_at")
    run(go())


# ── what the owner's order screen is told ────────────────────────────────────

def test_the_order_screen_hears_the_balance_is_too_low_and_how_much_there_is():
    async def go():
        from app.agents.delivery.router import order_auto_booking
        db, order = await _short_of_money()
        await auto.sweep(db, FakeRelay(), utcnow())
        got = await order_auto_booking(order["_id"], {"business_id": W, "user_id": "owner"}, db)
        assert got["auto"]["state"] == "waiting" and got["auto"]["problem"] == "low_balance"
        assert got["auto"]["next_at"] and got["balance"] == 0
    run(go())


def test_the_order_screen_hears_chowdecks_refusals_and_when_uri_gives_up(chowdeck_on):
    async def go():
        from app.agents.delivery.router import order_auto_booking
        db, order = await setup()
        await service.save_settings(db, W, {**PICKUP, "packing_minutes": 0, "only_when_open": False})
        relay, now = FakeRelay(create_error=ChowdeckError("no riders nearby", 422)), utcnow()
        assert await auto.sweep(db, relay, now) == {"retrying": 1}
        got = (await order_auto_booking(order["_id"], {"business_id": W, "user_id": "owner"}, db))["auto"]
        assert (got["state"], got["tries"], got["most_tries"]) == ("retrying", 1, 3) and got["error"] and got["next_at"]
        await auto.sweep(db, relay, now + timedelta(minutes=11))
        assert await auto.sweep(db, relay, now + timedelta(minutes=22)) == {"gave_up": 1}
        got = (await order_auto_booking(order["_id"], {"business_id": W, "user_id": "owner"}, db))["auto"]
        assert (got["state"], got["tries"]) == ("gave_up", 3) and "balance" not in got
        assert chowdeck_on[-1][0] == f"Book the rider for {order['order_number']}"
    run(go())


def test_an_order_uri_never_tried_has_nothing_to_say():
    async def go():
        from app.agents.delivery.router import order_auto_booking
        db, order = await setup()
        assert await order_auto_booking(order["_id"], {"business_id": W, "user_id": "owner"}, db) == {"auto": None}
    run(go())


def test_another_shops_order_is_not_found():
    async def go():
        from fastapi import HTTPException
        from app.agents.delivery.router import order_auto_booking
        db, order = await setup()
        with pytest.raises(HTTPException):
            await order_auto_booking(order["_id"], {"business_id": "someone-else", "user_id": "x"}, db)
    run(go())


# ── the customer's page ──────────────────────────────────────────────────────

def test_a_booked_rider_fills_its_own_step_before_on_the_way():
    async def go():
        from app.agents.checkout.service import _rider_booked_at
        db, order = await setup()
        await service.book(db, W, order["_id"], "owner", RiderRelay())
        saved = await db[ORDERS].find_one({"_id": order["_id"]})
        at = await _rider_booked_at(db, saved)
        assert at
        shown = progress.steps(saved, utcnow(), at)
        keys = [s["key"] for s in shown]
        assert keys.index("rider") == keys.index("on_the_way") - 1
        rider = shown[keys.index("rider")]
        assert rider["done"] and rider["label"] == "Rider booked" and rider["at"] == at
        assert not shown[keys.index("on_the_way")]["done"], "on the way only once the rider has picked it up"
    run(go())


def test_a_cancelled_or_failed_rider_has_no_step():
    async def go():
        from app.agents.checkout.service import _rider_booked_at
        db, order = await setup()
        await service.book(db, W, order["_id"], "owner", RiderRelay())
        for status in ("cancelled", "failed"):
            await db[JOBS].update_many({}, {"$set": {"status": status}})
            saved = await db[ORDERS].find_one({"_id": order["_id"]})
            assert await _rider_booked_at(db, saved) is None
            assert "rider" not in [s["key"] for s in progress.steps(saved, utcnow(), None)]
    run(go())


def test_no_rider_step_for_pickup():
    async def go():
        db, order = await setup()
        saved = await db[ORDERS].find_one({"_id": order["_id"]})
        saved["delivery"] = {**(saved.get("delivery") or {}), "method": "pickup"}
        assert "rider" not in [s["key"] for s in progress.steps(saved, utcnow(), utcnow())]
    run(go())
