"""Riders booked by themselves after an order is paid: on by default, off at the shop's choice, never twice."""
from datetime import timedelta

import pytest

from app.agents.catalog.models import utcnow
from app.agents.delivery import auto, service
from app.agents.delivery.chowdeck import ChowdeckError
from app.agents.delivery.models import JOBS
from app.agents.orders.models import ORDERS
from tests.test_onebox_delivery import FakeRelay, W, run, setup


@pytest.fixture(autouse=True)
def chowdeck_on(monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "CHOWDECK_API_KEY", "test", raising=False)
    told = []

    async def tell(db, order, title, text):
        told.append((title, text))
    monkeypatch.setattr(auto, "_tell", tell)
    return told


def test_on_by_default_waits_for_packing_then_books_once():
    async def go():
        db, order = await setup()
        s = await service.get_settings(db, W)
        assert s["auto_book"] is True and s["packing_minutes"] == 0 and s["only_when_open"] is True, "new shops: straight away"
        await service.save_settings(db, W, {"packing_minutes": 30})
        relay, now = FakeRelay(), utcnow()
        assert (await auto.sweep(db, relay, now)) == {"packing": 1} and not relay.calls
        assert (await auto.sweep(db, relay, now + timedelta(minutes=10))) == {}, "still packing"
        assert (await auto.sweep(db, relay, now + timedelta(minutes=31))) == {"booked": 1}
        assert [c[0] for c in relay.calls] == ["quote", "create"]
        job = await db[JOBS].find_one({})
        assert job["created_by"] == auto.ACTOR and job["status"] != "failed"
        assert (await auto.sweep(db, relay, now + timedelta(hours=1))) == {} and len(relay.calls) == 2, "never twice"
        assert (await db[ORDERS].find_one({"_id": order["_id"]}))[auto.FIELD]["state"] == "booked"
    run(go())


def test_off_means_the_shop_books_by_hand_as_before():
    async def go():
        db, order = await setup()
        s = await service.save_settings(db, W, {"enabled": True, "pickup_address": "7 Oba Dosumu, Ikeja, Lagos", "pickup_name": "Ada",
                                                "pickup_phone": "08099998888", "auto_book": False})
        assert s["auto_book"] is False and s["packing_minutes"] == 0
        relay = FakeRelay()
        assert await auto.sweep(db, relay, utcnow() + timedelta(days=1)) == {} and not relay.calls
        again = await service.save_settings(db, W, {"enabled": True, "pickup_address": "7 Oba Dosumu, Ikeja, Lagos", "pickup_name": "Ada",
                                                    "pickup_phone": "08099998888"})
        assert again["auto_book"] is False, "saving other settings keeps the choice"
    run(go())


def test_a_rider_the_shop_already_booked_is_left_alone():
    async def go():
        db, order = await setup()
        await service.save_settings(db, W, {"enabled": True, "pickup_address": "7 Oba Dosumu, Ikeja, Lagos", "pickup_name": "Ada",
                                            "pickup_phone": "08099998888", "packing_minutes": 0})
        relay = FakeRelay()
        await service.book(db, W, order["_id"], "owner", relay)
        assert await auto.sweep(db, relay, utcnow()) == {"shop_booked": 1} and len(relay.calls) == 2
    run(go())


def test_something_missing_is_told_once_and_booked_after_the_fix(chowdeck_on):
    async def go():
        db, order = await setup(top_up=0)
        await service.save_settings(db, W, {"enabled": True, "pickup_address": "7 Oba Dosumu, Ikeja, Lagos", "pickup_name": "Ada",
                                            "pickup_phone": "08099998888", "packing_minutes": 0})
        # The customer's phone is missing, so the rider can't book yet (no shop balance is needed any more).
        await db[ORDERS].update_one({"_id": order["_id"]}, {"$set": {"customer.phone": "", "delivery.phone": ""}})
        relay, now = FakeRelay(), utcnow()
        assert await auto.sweep(db, relay, now) == {"no_phone": 1}
        assert await auto.sweep(db, relay, now + timedelta(minutes=3)) == {"no_phone": 1}
        assert len(chowdeck_on) == 1 and "phone number is missing" in chowdeck_on[0][1], "told once"
        await db[ORDERS].update_one({"_id": order["_id"]}, {"$set": {"customer.phone": "08012345678"}})
        assert await auto.sweep(db, relay, now + timedelta(minutes=6)) == {"booked": 1}
    run(go())


def test_chowdeck_refusing_is_tried_again_then_left_to_the_shop(chowdeck_on):
    async def go():
        db, order = await setup()
        await service.save_settings(db, W, {"enabled": True, "pickup_address": "7 Oba Dosumu, Ikeja, Lagos", "pickup_name": "Ada",
                                            "pickup_phone": "08099998888", "packing_minutes": 0})
        relay, now = FakeRelay(create_error=ChowdeckError("no riders nearby", 422)), utcnow()
        got = [await auto.sweep(db, relay, now + timedelta(minutes=11 * i)) for i in range(4)]
        assert got == [{"retrying": 1}, {"retrying": 1}, {"gave_up": 1}, {}]
        assert "Book the rider" in chowdeck_on[-1][0] and "haven't been charged" in chowdeck_on[-1][1]
        from app.agents.delivery import balance
        assert await balance.get(db, W) == 500000, "every failed try was given back"
    run(go())


def test_orders_paid_before_it_was_on_and_closed_hours_wait(monkeypatch):
    async def go():
        db, order = await setup()
        assert await auto.sweep(db, FakeRelay(), utcnow() + timedelta(hours=7)) == {"paid_before": 1}, "no surprise riders"
        db, order = await setup()
        await service.save_settings(db, W, {"enabled": True, "pickup_address": "7 Oba Dosumu, Ikeja, Lagos", "pickup_name": "Ada",
                                            "pickup_phone": "08099998888", "packing_minutes": 0})
        later = (utcnow() + timedelta(hours=1)).replace(microsecond=0)

        async def closed(*_):
            return later
        monkeypatch.setattr(auto, "opens_at", closed)
        assert await auto.sweep(db, FakeRelay(), utcnow()) == {"closed": 1}
        assert (await db[ORDERS].find_one({"_id": order["_id"]}))[auto.FIELD]["next_at"] == later
    run(go())


def test_the_settings_say_what_is_missing():
    async def go():
        db, order = await setup(top_up=0)
        s = await service.get_settings(db, W)
        # A shop balance is no longer required, so a set-up shop is ready with nothing missing.
        assert await auto.readiness(db, W, s) == []
        assert "Your pickup address" in await auto.readiness(db, W, {**s, "pickup_address": ""})
        with pytest.raises(Exception):
            await service.save_settings(db, W, {"enabled": True, "pickup_address": "x", "pickup_name": "y", "pickup_phone": "08099998888",
                                                "packing_minutes": 5000})
    run(go())


def test_opening_hours_are_read_in_lagos_time():
    from datetime import datetime
    from app.agents.checkout import pickup

    async def go():
        from mongomock_motor import AsyncMongoMockClient
        db = AsyncMongoMockClient()["t"]
        assert await auto.opens_at(db, W, utcnow()) is None, "no hours set: any time"
        await pickup.save(db, W, {"days": [0, 1, 2, 3, 4], "from": "09:00", "to": "18:00"}, "o")
        monday_noon_lagos = datetime(2026, 12, 21, 11, 0)          # 12:00 in Lagos (UTC+1)
        assert await auto.opens_at(db, W, monday_noon_lagos) is None
        friday_night = datetime(2026, 12, 25, 20, 0)                # 21:00 Friday in Lagos
        assert await auto.opens_at(db, W, friday_night) == datetime(2026, 12, 28, 8, 0), "Monday 9am Lagos"
    run(go())
