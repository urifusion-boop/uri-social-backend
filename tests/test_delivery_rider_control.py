"""The shop decides when its riders are booked, and everyone sees the rider once Chowdeck assigns one.

Settings: booking on or off, packing time in any minutes, only while open or any time; saving one keeps the rest.
Timing: at the moment of payment with no packing time, else payment time plus packing time; changes apply to waiting orders.
Tracking: the rider's name, phone and vehicle reach the owner (bell + order) and the customer (message + order page)."""
import asyncio
from datetime import timedelta

import httpx
import pytest

from app.agents.catalog.models import utcnow
from app.agents.delivery import auto, chowdeck, service
from app.agents.delivery.models import DeliveryError, JOBS
from app.agents.orders import service as orders
from app.agents.orders.models import ORDERS
from tests.test_onebox_delivery import FakeRelay, W, run, setup

PICKUP = {"enabled": True, "pickup_address": "7 Oba Dosumu, Ikeja, Lagos", "pickup_name": "Ada Shoes", "pickup_phone": "08099998888"}
TUNDE = {"name": "Tunde Bello", "phone": "08031112222", "vehicle": "Motorbike", "plate": "LAG-123XY"}


@pytest.fixture(autouse=True)
def bell(monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "CHOWDECK_API_KEY", "test", raising=False)
    rang = []

    async def tell(db, order, title, text):
        rang.append((title, text))
    monkeypatch.setattr(auto, "_tell", tell)
    return rang


class RiderRelay(FakeRelay):
    """Chowdeck as the rider moves: set `status` and `driver` between checks."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.driver = {}

    async def get(self, reference):
        self.calls.append(("get", reference))
        return {"reference": reference, "status": self.status, "tracking_url": "https://track.example/CD-123",
                "driver": dict(self.driver), "fields": ["driver", "reference", "status", "tracking_url"]}


# ── settings ─────────────────────────────────────────────────────────────────

def test_new_shops_book_straight_away_only_while_open_and_all_of_it_is_theirs_to_change():
    async def go():
        db, _ = await setup()
        s = await service.get_settings(db, W)
        assert (s["auto_book"], s["packing_minutes"], s["only_when_open"]) == (True, 0, True)
        s = await service.save_settings(db, W, {"auto_book": False, "packing_minutes": 2, "only_when_open": False})
        assert (s["auto_book"], s["packing_minutes"], s["only_when_open"]) == (False, 2, False)
    run(go())


def test_saving_one_setting_keeps_every_other_one():
    async def go():
        db, _ = await setup()
        s = await service.save_settings(db, W, {"packing_minutes": 7})
        assert s["packing_minutes"] == 7 and s["enabled"] is True
        assert (s["pickup_address"], s["pickup_name"], s["pickup_phone"]) == ("7 Oba Dosumu, Ikeja, Lagos", "Ada Shoes", "08099998888")
        s = await service.save_settings(db, W, {"only_when_open": False})
        assert s["packing_minutes"] == 7 and s["pickup_address"] and s["only_when_open"] is False
    run(go())


@pytest.mark.parametrize("minutes", [0, 1, 2, 7, 45, 1440])
def test_any_packing_time_in_minutes_up_to_a_day(minutes):
    async def go():
        db, _ = await setup()
        assert (await service.save_settings(db, W, {"packing_minutes": minutes}))["packing_minutes"] == minutes
    run(go())


@pytest.mark.parametrize("bad", [-1, 1441, "5", 2.5, True, None])
def test_a_packing_time_that_isnt_whole_minutes_is_refused(bad):
    async def go():
        db, _ = await setup()
        with pytest.raises(DeliveryError):
            await service.save_settings(db, W, {"packing_minutes": bad})
    run(go())


@pytest.mark.parametrize("key", ["auto_book", "only_when_open", "enabled"])
def test_switches_must_be_true_or_false(key):
    async def go():
        db, _ = await setup()
        with pytest.raises(DeliveryError):
            await service.save_settings(db, W, {key: "yes"})
    run(go())


def test_turning_delivery_on_still_needs_the_pickup_details():
    async def go():
        db, _ = await setup()
        with pytest.raises(DeliveryError) as e:
            await service.save_settings(db, W, {"pickup_address": ""})
        assert e.value.reason == "incomplete"
    run(go())


# ── timing ───────────────────────────────────────────────────────────────────

def test_with_no_packing_time_the_rider_is_booked_the_moment_payment_lands(bell):
    async def go():
        db, order = await setup()
        relay = FakeRelay()
        assert await auto.paid_now(db, order["_id"], relay) == "booked"
        assert [c[0] for c in relay.calls] == ["quote", "create"]
        assert bell[-1][0] == f"Rider booked for {order['order_number']}" and "₦1,650 from your delivery balance" in bell[-1][1]
        assert await auto.paid_now(db, order["_id"], relay) is None and len(relay.calls) == 2, "never twice"
        assert await auto.sweep(db, relay, utcnow()) == {} and len(relay.calls) == 2
    run(go())


def test_packing_time_counts_from_the_payment_not_from_when_uri_first_looked():
    async def go():
        db, order = await setup()
        await service.save_settings(db, W, {"packing_minutes": 2})
        paid = utcnow().replace(microsecond=0)
        relay = FakeRelay()
        assert await auto.paid_now(db, order["_id"], relay, paid) == "packing" and not relay.calls
        saved = (await db[ORDERS].find_one({"_id": order["_id"]}))[auto.FIELD]
        assert saved["paid_at"] == paid and saved["next_at"] == paid + timedelta(minutes=2)
        assert await auto.sweep(db, relay, paid + timedelta(seconds=90)) == {}, "not due yet"
        assert await auto.sweep(db, relay, paid + timedelta(minutes=2, seconds=1)) == {"booked": 1}
    run(go())


def test_a_new_packing_time_applies_to_orders_already_waiting():
    async def go():
        db, order = await setup()
        await service.save_settings(db, W, {"packing_minutes": 30})
        relay, paid = FakeRelay(), utcnow()
        assert await auto.paid_now(db, order["_id"], relay, paid) == "packing"
        await service.save_settings(db, W, {"packing_minutes": 0})
        assert await auto.sweep(db, relay, paid + timedelta(seconds=20)) == {"booked": 1}, "not 30 minutes later"
    run(go())


def test_an_order_first_seen_late_is_still_timed_from_its_payment():
    async def go():
        db, order = await setup()
        await service.save_settings(db, W, {"packing_minutes": 5})
        relay = FakeRelay()
        assert await auto.sweep(db, relay, utcnow() + timedelta(minutes=6)) == {"booked": 1}, "5 minutes after paying, booked"
    run(go())


def test_only_when_open_is_the_shops_choice(monkeypatch):
    async def go():
        later = (utcnow() + timedelta(hours=3)).replace(microsecond=0)

        async def closed(*_):
            return later
        monkeypatch.setattr(auto, "opens_at", closed)
        db, order = await setup()
        assert await auto.sweep(db, FakeRelay(), utcnow()) == {"closed": 1}
        await service.save_settings(db, W, {"only_when_open": False})
        assert await auto.sweep(db, FakeRelay(), utcnow() + timedelta(seconds=15)) == {"booked": 1}, "any time, at once"
    run(go())


def test_booking_turned_off_books_nothing_even_at_payment():
    async def go():
        db, order = await setup()
        await service.save_settings(db, W, {"auto_book": False})
        relay = FakeRelay()
        assert await auto.paid_now(db, order["_id"], relay) is None and not relay.calls
    run(go())


def test_a_payment_asks_for_its_rider_straight_away(monkeypatch):
    async def go():
        asked = []
        monkeypatch.setattr(auto, "right_away", lambda db, order_id: asked.append(order_id))
        db, order = await setup(paid=False)
        await orders.record_payment(db, W, order["_id"], order["total"], "merchant_recorded", "u")
        assert asked == [order["_id"]]
    run(go())


@pytest.mark.rider_at_payment
def test_the_payment_books_the_rider_in_the_background(monkeypatch):
    async def go():
        relay = FakeRelay()
        monkeypatch.setattr(chowdeck, "default_client", lambda: relay)
        db, order = await setup(paid=False)
        await orders.record_payment(db, W, order["_id"], order["total"], "merchant_recorded", "u")
        await asyncio.gather(*list(auto._RUNNING))
        assert [c[0] for c in relay.calls] == ["quote", "create"]
        assert (await db[ORDERS].find_one({"_id": order["_id"]}))[auto.FIELD]["state"] == "booked"
    run(go())


def test_the_quick_check_runs_every_few_seconds():
    assert auto.CHECK_SECONDS <= 15


# ── the rider ────────────────────────────────────────────────────────────────

async def _booked():
    db, order = await setup()
    relay = RiderRelay()
    await service.book(db, W, order["_id"], "owner", relay)
    return db, order, relay, await db[JOBS].find_one({})


def test_an_assigned_rider_reaches_the_owner_the_order_and_the_customer(bell):
    async def go():
        db, order, relay, job = await _booked()
        relay.driver = dict(TUNDE)
        job = await service.refresh(db, job, relay)
        assert job["driver"] == TUNDE and job["rider_at"] and job["chowdeck_fields"]
        saved = await db[ORDERS].find_one({"_id": order["_id"]})
        assert saved["delivery"]["rider"] == TUNDE and saved["delivery"]["rider_status"] == "preparing"
        assert bell[-1][0] == f"Rider assigned for {order['order_number']}"
        assert "Tunde Bello (08031112222, Motorbike LAG-123XY) is coming to pick up" in bell[-1][1]
        note = await db["order_notifications"].find_one({"kind": "delivery_rider"})
        assert note["text"].startswith(f"Tunde Bello (08031112222) is your rider for order {order['order_number']} on a Motorbike LAG-123XY.")
        assert "Track it here: https://track.example/CD-123" in note["text"]
        await service.refresh(db, job, relay)
        assert await db["order_notifications"].count_documents({"kind": "delivery_rider"}) == 1, "told once"
    run(go())


def test_a_new_rider_after_a_swap_is_news_again(bell):
    async def go():
        db, order, relay, job = await _booked()
        relay.driver = dict(TUNDE)
        job = await service.refresh(db, job, relay)
        relay.driver = {"name": "Ngozi Okafor", "phone": "08045556666"}
        await service.refresh(db, job, relay)
        texts = [n["text"] async for n in db["order_notifications"].find({"kind": "delivery_rider"})]
        assert len(texts) == 2 and texts[1].startswith("Ngozi Okafor (08045556666) is your rider")
    run(go())


def test_each_step_rings_the_owners_bell_and_is_kept_on_the_booking(bell):
    async def go():
        db, order, relay, job = await _booked()
        n = order["order_number"]
        for status in ("awaiting_pickup", "in_transit", "success"):
            relay.status = status
            job = await service.refresh(db, job, relay)
        titles = [t for t, _ in bell]
        assert titles[-3:] == [f"Rider at pickup for {n}", f"{n} is on its way", f"{n} delivered"]
        assert [h["status"] for h in job["history"]] == ["preparing", "awaiting_pickup", "in_transit", "success"]
        assert (await db[ORDERS].find_one({"_id": order["_id"]}))["delivery"]["rider_status"] == "success"
    run(go())


def test_a_failed_delivery_tells_the_owner(bell):
    async def go():
        db, order, relay, job = await _booked()
        relay.status = "rejected"
        await service.refresh(db, job, relay)
        assert bell[-1][0] == f"Delivery failed for {order['order_number']}"
    run(go())


def test_nothing_new_from_chowdeck_rings_nothing(bell):
    async def go():
        db, order, relay, job = await _booked()
        before = len(bell)
        await service.refresh(db, job, relay)
        await service.refresh(db, job, relay)
        assert len(bell) == before
    run(go())


def test_the_customers_page_shows_the_rider_and_only_their_own_browser_gets_the_phone():
    async def go():
        from app.agents.checkout.service import _tracking
        db, order, relay, job = await _booked()
        saved = await db[ORDERS].find_one({"_id": order["_id"]})
        before = _tracking(saved, True)
        assert before["assigned"] is False and before["step"] == "booked" and "rider" not in before
        relay.driver, relay.status = dict(TUNDE), "awaiting_pickup"
        await service.refresh(db, job, relay)
        saved = await db[ORDERS].find_one({"_id": order["_id"]})
        mine, shared = _tracking(saved, True), _tracking(saved, False)
        assert mine["assigned"] and mine["step"] == "at_pickup" and mine["rider"] == TUNDE
        assert shared["rider"] == {k: v for k, v in TUNDE.items() if k != "phone"} and shared["code"] == ""
    run(go())


def test_the_owner_sees_the_rider_and_its_steps():
    async def go():
        from app.agents.delivery.router import _job
        db, order, relay, job = await _booked()
        relay.driver, relay.status = dict(TUNDE), "in_transit"
        shown = _job(await service.refresh(db, job, relay))
        assert shown["driver"] == TUNDE and shown["rider_at"]
        assert [h["status"] for h in shown["history"]] == ["preparing", "in_transit"]
        assert "chowdeck_fields" not in shown
    run(go())


# ── reading Chowdeck ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("data, want", [
    ({"driver": {"name": "Tunde", "phone": "0803", "vehicle": "Bike", "plate_number": "AB1"}},
     {"name": "Tunde", "phone": "0803", "vehicle": "Bike", "plate": "AB1"}),
    ({"rider": {"first_name": "Ngozi", "last_name": "Okafor", "phone_number": "0804", "vehicle": {"type": "Car", "plate_number": "XY2"}}},
     {"name": "Ngozi Okafor", "phone": "0804", "vehicle": "Car", "plate": "XY2"}),
    ({"dispatcher": {"full_name": "Ade", "mobile": "0805", "photo": "https://img.example/a.jpg"}},
     {"name": "Ade", "phone": "0805", "photo": "https://img.example/a.jpg"}),
    ({"driver": {"name": "Ade", "photo": "http://not-safe.example/a.jpg"}}, {"name": "Ade"}),
    ({"driver": {}}, {}),
    ({"driver": None, "rider": "pending"}, {}),
    ({}, {}),
])
def test_the_rider_is_read_from_whatever_chowdeck_calls_it(data, want):
    assert chowdeck.rider_of(data) == want


def test_reading_a_delivery_keeps_the_field_names_chowdeck_sent():
    async def go():
        def answer(request):
            return httpx.Response(200, json={"status": "success", "data": {
                "status": "awaiting_pickup", "tracking_url": "https://t", "reference": "R1",
                "rider": {"name": "Tunde", "phone": "0803"}}})
        relay = chowdeck.RelayClient("sk_test_x", "https://api.chowdeck.test", transport=httpx.MockTransport(answer))
        got = await relay.get("R1")
        assert got["status"] == "awaiting_pickup" and got["driver"] == {"name": "Tunde", "phone": "0803"}
        assert got["fields"] == ["reference", "rider", "status", "tracking_url"]
    run(go())
