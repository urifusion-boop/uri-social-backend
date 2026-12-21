"""Chowdeck: a price at checkout, one button to send the rider, and the order moving with it."""
import json
from datetime import timedelta

import httpx
import pytest

from app.agents.catalog.models import utcnow
from app.agents.checkout.riders import flow, practice, shop
from app.agents.checkout.riders.base import NoAnswer, NotCovered, NotFound, Place, Quote, RiderError, Trip
from app.agents.checkout.riders.chowdeck import Chowdeck
from app.agents.orders.models import ORDERS
from tests.test_checkout import ADA, details, env, orders_env, place, start  # noqa: F401
from tests.test_order_updates import chat, meta, step  # noqa: F401
from tests.test_orders import item
from tests.test_orders_scenarios import run

SHOP = {"on": True, "address": "5 Allen Avenue, Ikeja, Lagos", "contact_name": "Naya", "contact_phone": "+234 803 111 2222"}


@pytest.fixture()
def on(env, monkeypatch):
    from app.agents.checkout.router import settings_router
    if not any(getattr(r, "path", "") == "/checkout-settings/riders" for r in env.app.routes):
        env.app.include_router(settings_router)
    monkeypatch.setenv("APP_ENV", "development")

    async def no_key():
        return ""
    monkeypatch.setattr(practice, "_price_key", no_key)
    res = env.put("/checkout-settings/riders", json=SHOP)
    assert res.status_code == 200, res.text
    return env


def paid(env, address=ADA["address"], conv=""):
    shoe = item(env, sku=f"R{utcnow().timestamp()}", initial_quantity=5)
    _, order, url = start(env, shoe=shoe, **({"source": "onebox", "source_ref": conv} if conv else {}))
    key = details(env, url, method="courier", address=address)["key"]
    got = place(env, url)
    assert got.status_code == 200, got.text
    assert env.post(f"/orders/{order['id']}/payments", json={"amount": got.json()["total"]}).status_code == 200
    return order["id"], url, key


def send(env, oid, **body):
    res = env.post(f"/orders/{oid}/rider", json=body)
    assert res.status_code == 200, res.text
    return res.json()["rider"]


def go(env, oid):
    res = env.post(f"/orders/{oid}/rider/practice")
    assert res.status_code == 200, res.text
    return res.json()["rider"]


def later(env, oid, **ago):
    past = utcnow() - timedelta(**(ago or {"minutes": 5}))
    run(env.db[ORDERS].update_one({"_id": oid}, {"$set": {"rider.checked_at": past, "rider.next_check_at": past, "rider.at": past}}))


def texts(env, oid):
    return [n["text"] for n in env.get(f"/orders/{oid}/notifications").json()["notifications"]]


class Fake(practice.Practice):
    """Chowdeck saying whatever a test needs."""
    def __init__(self, **says):
        super().__init__()
        self.says, self.booked, self.stopped = says, [], []

    async def _say(self, what, usual):
        got = self.says.get(what, usual)
        if isinstance(got, Exception):
            raise got
        return got

    async def quote(self, start, end):
        return await self._say("quote", Quote(7, 200_000))

    async def book(self, quote, start, end, reference, note, code):
        self.booked.append((quote, start, end, reference, code))
        return await self._say("book", Trip("finding", code=code))

    async def look(self, rider):
        return await self._say("look", Trip("finding"))

    async def stop(self, rider, reason):
        self.stopped.append(rider["reference"])
        await self._say("stop", None)


@pytest.fixture()
def co(on, monkeypatch):
    fake = Fake()

    async def current():
        return fake
    monkeypatch.setattr(practice, "current", current)
    return fake


# ── where riders are offered ─────────────────────────────────────────────────

def test_never_available_outside_staging(on, monkeypatch):
    for name in ("production", "prod", ""):
        monkeypatch.setenv("APP_ENV", name)
        assert run(shop.company()) is None
        assert on.get("/checkout-settings/riders").json()["available"] is False
        assert on.put("/checkout-settings/riders", json=SHOP).status_code == 409
        _, _, url = start(on, shoe=item(on, sku=f"P{name}"))
        assert "courier" not in [o["method"] for o in on.get(url).json()["delivery_options"]]


def test_a_real_key_on_staging_only_makes_the_prices_real(on, monkeypatch):
    asked = []

    def answer(req):
        asked.append(req.url.path)
        return httpx.Response(200, json={"status": "success", "data": {"id": 5, "total_amount": 210000}})

    async def current():
        return practice.Practice(Chowdeck("k", httpx.MockTransport(answer)))
    monkeypatch.setattr(practice, "current", current)
    oid, _, _ = paid(on)
    assert send(on, oid)["fee"] == 210_000
    for _ in range(3):
        go(on, oid)
    assert set(asked) == {"/relay/delivery/fee"}, "nothing was ever booked"


def test_the_shop_has_to_say_where_to_collect(on):
    for bad in ({"address": "Ikeja"}, {"contact_name": ""}, {"contact_phone": "123"}, {"contact_phone": "+44 7700 900123"}):
        assert on.put("/checkout-settings/riders", json={**SHOP, **bad}).status_code == 400, bad
    assert on.get("/checkout-settings/riders").json()["contact_phone"] == "08031112222"
    on.put("/checkout-settings/riders", json={"on": False})
    got = on.get("/checkout-settings/riders").json()
    assert got["on"] is False and got["address"] == SHOP["address"]


# ── the price at checkout ────────────────────────────────────────────────────

def test_the_customer_sees_the_riders_price_before_agreeing(on, co):
    _, order, url = start(on)
    assert [o["method"] for o in on.get(url).json()["delivery_options"]][:2] == ["courier", "delivery"]
    got = details(on, url, method="courier")
    assert got["fees_total"] == 200_000 and got["total"] == 4_700_000 and got["delivery"]["method"] == "courier"
    assert details(on, url, method="delivery")["total"] == 4_500_000, "the shop's own fee comes back"
    got = details(on, url, method="courier")
    assert got["total"] == 4_700_000
    line = got["lines"][0]["id"]
    assert on.patch(f"{url}/lines", json={"lines": [{"id": line, "quantity": 2}]}).json()["total"] == 9_200_000


def test_an_address_or_number_a_rider_cannot_use(on, co):
    _, _, url = start(on)
    put = lambda **o: on.put(f"{url}/details", json={**ADA, "method": "courier", **o})
    assert "phone" in put(phone="+44 7700 900123").json()["detail"]["fields"]
    co.says["quote"] = NotCovered("x")
    res = put()
    assert res.status_code == 422 and "No rider covers" in res.json()["detail"]["fields"]["address"]
    co.says["quote"] = NoAnswer("x")
    assert "method" in put().json()["detail"]["fields"] and on.get(url).json()["has_details"] is False
    assert put(method="delivery").status_code == 200


def test_a_price_that_moved_is_shown_before_placing(on, co):
    _, order, url = start(on)
    total = details(on, url, method="courier")["total"]
    old = utcnow() - timedelta(hours=1)
    run(on.db[ORDERS].update_one({"_id": order["id"]}, {"$set": {"courier.at": old}}))
    co.says["quote"] = NoAnswer("down")
    assert place(on, url, total + 1).status_code == 409
    co.says["quote"] = Quote(8, 260_000)
    res = place(on, url, total)
    assert res.status_code == 409 and res.json()["detail"]["reason"] == "price_changed"
    assert on.get(url).json()["total"] == 4_760_000 and place(on, url).status_code == 200


def test_too_many_addresses_stop(on, co):
    _, order, url = start(on)
    run(on.db[ORDERS].update_one({"_id": order["id"]}, {"$set": {"courier_tries": flow.MOST_QUOTES}}))
    assert on.put(f"{url}/details", json={**ADA, "method": "courier"}).status_code == 429


# ── sending the rider ────────────────────────────────────────────────────────

def test_one_button_and_the_order_follows_the_rider(on):
    oid, url, key = paid(on, conv=chat(on))
    assert on.get(f"/orders/{oid}").json()["can_send_rider"]
    rider = send(on, oid)
    assert rider["state"] == "finding" and len(rider["code"]) == 4 and rider["problem"] == ""
    got = on.get(f"/orders/{oid}").json()
    assert got["stage"] == "packed" and not got["can_send_rider"]
    assert send(on, oid)["code"] == rider["code"], "a second tap sends nobody else"
    assert go(on, oid)["state"] == "coming" and on.get(f"/orders/{oid}").json()["stage"] == "packed"
    assert go(on, oid)["state"] == "out" and on.get(f"/orders/{oid}").json()["stage"] == "on_the_way"
    said = [t for t in texts(on, oid) if "on its way!" in t]
    assert len(said) == 1 and rider["code"] in said[0] and "Musa" in said[0]
    mine, other = on.get(url, headers={"X-Checkout-Key": key}).json(), on.get(url)
    assert mine["rider"]["code"] == rider["code"] and mine["cancel"] == ""
    assert rider["code"] not in other.text, "a forwarded link never shows the code"
    assert go(on, oid)["state"] == "delivered"
    got = on.get(f"/orders/{oid}").json()
    assert got["status"] == "completed" and on.get(url).json()["rider"] is None
    assert on.post(f"/orders/{oid}/rider/practice").status_code == 409


def test_nothing_goes_out_unpaid_or_while_the_customer_wants_to_cancel(on, co):
    _, order, url = start(on)
    details(on, url, method="courier")
    place(on, url)
    assert on.post(f"/orders/{order['id']}/rider", json={}).status_code == 409
    oid, url, _ = paid(on)
    on.post(f"{url}/cancel", json={"reason": "mistake"})
    assert on.post(f"/orders/{oid}/rider", json={}).status_code == 409 and co.booked == []


def test_a_higher_price_asks_the_shop_first(on, co):
    oid, _, _ = paid(on)
    co.says["quote"] = Quote(9, 310_000)
    rider = send(on, oid)
    assert (rider["state"], rider["fee"], rider["paid"]) == ("price", 310_000, 200_000) and co.booked == []
    assert on.get(f"/orders/{oid}").json()["stage"] == "queued" and not any("packed" in t for t in texts(on, oid))
    co.says["quote"] = Quote(9, 320_000)
    assert send(on, oid, up_to=310_000)["state"] == "price", "it rose again, so ask again"
    assert send(on, oid, up_to=320_000)["state"] == "finding" and len(co.booked) == 1


def test_a_refused_booking_tells_the_shop_and_not_the_customer(on, co):
    oid, _, _ = paid(on, conv=chat(on))
    before = texts(on, oid)
    for wrong in ({"book": RiderError("Your Chowdeck balance is too low")}, {"quote": NotCovered("x")}, {"quote": NoAnswer("x")}):
        co.says.clear()
        co.says.update(wrong)
        rider = send(on, oid)
        assert rider["state"] == "failed" and rider["problem"] and rider["code"] == ""
    assert texts(on, oid) == before and on.get(f"/orders/{oid}").json()["can_send_rider"]
    co.says.clear()
    assert send(on, oid)["state"] == "finding"


def test_no_answer_never_books_a_second_rider(on, co):
    oid, _, _ = paid(on)
    co.says.update(book=NoAnswer("timeout"), look=NoAnswer("still down"))
    assert send(on, oid)["state"] == "unsure" and send(on, oid)["state"] == "unsure" and len(co.booked) == 1
    later(on, oid)
    run(flow.sweep(on.db))
    assert on.get(f"/orders/{oid}").json()["rider"]["state"] == "unsure"
    co.says["look"] = Trip("coming", "Tola", "0801")
    later(on, oid)
    run(flow.sweep(on.db))
    got = on.get(f"/orders/{oid}").json()
    assert got["rider"]["state"] == "coming" and got["stage"] == "packed" and len(co.booked) == 1


def test_a_booking_that_never_arrived_can_be_tried_again(on, co):
    oid, _, _ = paid(on, conv=chat(on))
    co.says.update(book=NoAnswer("timeout"), look=NotFound("x"))
    send(on, oid)
    later(on, oid, seconds=90)
    run(flow.sweep(on.db))
    assert on.get(f"/orders/{oid}").json()["rider"]["state"] == "unsure", "too soon to be sure"
    later(on, oid)
    run(flow.sweep(on.db))
    got = on.get(f"/orders/{oid}").json()
    assert got["rider"]["state"] == "failed" and got["can_send_rider"] and "No rider booked" in on.alerts[-1][0]
    first = co.booked[0][3]
    co.says.clear()
    send(on, oid)
    assert co.booked[1][3] != first


def test_a_rider_who_cancels_before_and_after_collecting(on, co):
    oid, url, key = paid(on, conv=chat(on))
    send(on, oid)
    co.says["look"] = Trip("cancelled")
    later(on, oid)
    run(flow.sweep(on.db))
    got = on.get(f"/orders/{oid}").json()
    assert got["rider"]["state"] == "cancelled" and got["stage"] == "packed" and got["can_send_rider"] and "Rider cancelled" in on.alerts[-1][0]
    assert on.get(url, headers={"X-Checkout-Key": key}).json()["rider"] is None
    co.says["look"] = Trip("out")
    assert send(on, oid)["state"] == "finding", "what the customer paid wasn't used"
    later(on, oid)
    run(flow.sweep(on.db))
    co.says["look"] = Trip("cancelled")
    later(on, oid)
    run(flow.sweep(on.db))
    got = on.get(f"/orders/{oid}").json()
    assert got["stage"] == "delivery_failed" and "where the parcel is" in got["rider"]["problem"]
    again = send(on, oid)
    assert (again["state"], again["paid"]) == ("price", 0), "the first rider used up what the customer paid"
    assert send(on, oid)["state"] == "price", "and it stays used up"
    assert send(on, oid, up_to=200_000)["state"] == "finding" and on.get(f"/orders/{oid}").json()["stage"] == "packed"


def test_old_or_unknown_news_changes_nothing(on, co):
    oid, _, _ = paid(on)
    send(on, oid)
    for says, want in (("out", "out"), ("coming", "out"), ("", "out"), ("finding", "out")):
        co.says["look"] = Trip(says)
        later(on, oid)
        run(flow.sweep(on.db))
        assert on.get(f"/orders/{oid}").json()["rider"]["state"] == want


def test_the_team_moving_it_by_hand_is_respected(on, co):
    oid, _, _ = paid(on)
    send(on, oid)
    step(on, {"id": oid}, "fulfilled")
    co.says["look"] = Trip("delivered")
    later(on, oid)
    run(flow.sweep(on.db))
    got = on.get(f"/orders/{oid}").json()
    assert got["status"] == "completed" and got["rider"]["state"] == "delivered"


def test_no_rider_for_a_while_is_said_once(on, co):
    oid, _, _ = paid(on, conv=chat(on))
    send(on, oid)
    on.alerts.clear()
    for _ in range(2):
        later(on, oid, minutes=20)
        run(flow.sweep(on.db))
    assert len(on.alerts) == 1 and "Still no rider" in on.alerts[0][0]


# ── calling it off ───────────────────────────────────────────────────────────

def test_cancelling_the_order_calls_the_rider_off_first(on, co):
    oid, _, _ = paid(on)
    send(on, oid)
    for wrong in (NoAnswer("x"), RiderError("Chowdeck can't cancel this rider any more.")):
        co.says["stop"] = wrong
        assert on.post(f"/orders/{oid}/cancel", json={"reason": "x"}).status_code in (409, 502)
        assert on.get(f"/orders/{oid}").json()["status"] == "in_progress", "never cancelled while a rider may still come"
    co.says.clear()
    assert on.post(f"/orders/{oid}/cancel", json={"reason": "x"}).json()["status"] == "cancelled" and co.stopped


def test_cancelling_only_the_rider(on, co):
    oid, _, _ = paid(on)
    send(on, oid)
    assert on.post(f"/orders/{oid}/rider/cancel").json() ["rider"]["state"] == "stopped"
    assert on.get(f"/orders/{oid}").json()["can_send_rider"]
    send(on, oid)
    co.says["look"] = Trip("out")
    later(on, oid)
    run(flow.sweep(on.db))
    assert on.post(f"/orders/{oid}/rider/cancel").status_code == 409
    assert on.post(f"/orders/{oid}/cancel", json={"reason": "x"}).status_code == 409


def test_a_webhook_only_makes_us_look(on, co):
    oid, _, _ = paid(on)
    send(on, oid)
    ref = co.booked[0][3]
    later(on, oid)
    said = {"category": "ORDER_COMPLETE", "payload": {"reference": ref, "status": "completed"}}
    assert on.post("/checkout/webhooks/chowdeck", json=said).status_code == 200
    assert on.get(f"/orders/{oid}").json()["rider"]["state"] == "finding"
    co.says["look"] = Trip("coming")
    later(on, oid)
    on.post("/checkout/webhooks/chowdeck", json=said)
    assert run(on.db[ORDERS].find_one({"_id": oid}))["rider"]["state"] == "coming"
    assert on.post("/checkout/webhooks/chowdeck", content=b"[1").status_code == 400
    for odd in ([], {"payload": 3}, {"payload": {"reference": {"$ne": 1}}}):
        assert on.post("/checkout/webhooks/chowdeck", json=odd).status_code == 200


def test_the_practice_words(on):
    _, _, url = start(on)
    assert on.put(f"{url}/details", json={**ADA, "method": "courier", "address": "no cover street"}).status_code == 422
    oid, _, _ = paid(on, "1 Price Up Road, Yaba")
    rider = send(on, oid)
    assert rider["state"] == "price" and send(on, oid, up_to=rider["fee"])["state"] == "finding"
    oid, _, _ = paid(on, "1 No Rider Road, Yaba")
    assert send(on, oid)["state"] == "failed"
    oid, _, _ = paid(on, "1 Rider Cancels Road, Yaba")
    send(on, oid)
    assert go(on, oid)["state"] == "cancelled"


# ── speaking Chowdeck ────────────────────────────────────────────────────────

def talk(status, body, seen=None):
    def answer(req):
        if seen is not None:
            seen.append((req.method, req.url.path, req.headers["authorization"], json.loads(req.content or b"{}")))
        if isinstance(body, Exception):
            raise body
        return httpx.Response(status, json=body)
    return Chowdeck("key1", httpx.MockTransport(answer))


A, B = Place("Naya", "08031112222", "Ikeja"), Place("Ada", "08035550142", "Lekki")


def test_what_we_send_chowdeck_and_how_we_read_it():
    seen = []
    ok = lambda data: {"status": "success", "message": "ok", "data": data}
    assert run(talk(200, ok({"id": 18987, "total_amount": 210000}), seen).quote("Ikeja", "Lekki")) == Quote(18987, 210000)
    trip = run(talk(200, ok({"reference": "r", "status": "preparing", "delivery_pin": 4821, "tracking_url": "https://track.chowdeck.com/x"}), seen)
               .book(Quote(18987, 1), A, B, "r", "Blue gate", "4821"))
    assert (trip.state, trip.code, trip.track) == ("finding", "4821", "https://track.chowdeck.com/x")
    assert seen[0] == ("POST", "/relay/delivery/fee", "Bearer key1", {"source_address_string": "Ikeja", "destination_address_string": "Lekki"})
    sent = seen[1][3]
    assert sent["fee_id"] == 18987 and sent["delivery_pin"] == 4821 and sent["reference"] == "r" and sent["user_action"] == "sending"
    assert sent["destination_contact"] == {"name": "Ada", "phone": "08035550142", "country_code": "NG"}
    for word, state in (("awaiting_pickup", "coming"), ("in_transit", "out"), ("picked", "out"), ("success", "delivered"), ("completed", "delivered"),
                        ("rejected", "cancelled"), ("cancelled", "cancelled"), ("brand_new", "")):
        got = run(talk(200, ok({"reference": "r", "status": word, "driver": {"first_name": "Musa", "phone": "0802 555"}})).look({"reference": "r"}))
        assert (got.state, got.name, got.phone) == (state, "Musa", "0802555")
    run(talk(200, {"status": "success", "message": "ok"}, seen).stop({"reference": "r"}, ""))
    assert seen[-1][:2] == ("POST", "/relay/delivery/r/cancel") and seen[-1][3]["reason"]


def test_a_code_chowdeck_did_not_take_is_never_shown():
    trip = run(talk(200, {"status": "success", "data": {"status": "preparing", "tracking_url": "https://evil.test/x"}}).book(Quote(1, 1), A, B, "r", "", "4821"))
    assert trip.code == "" and trip.track == ""


def test_a_no_and_a_silence_are_told_apart():
    no = lambda m: {"status": "failed", "message": m}
    book = lambda c: run(c.book(Quote(1, 1), A, B, "r", "", "4821"))
    for said, words in (("Insufficient funds in wallet", "balance is too low"), ("This delivery fee has expired", "price ran out"), ("Nope", "Nope")):
        with pytest.raises(RiderError, match=words):
            book(talk(400, no(said)))
    for quiet in (talk(400, no("Possible duplicate order. Please send unique reference")), talk(502, {}), talk(200, httpx.ReadTimeout("x"))):
        with pytest.raises(NoAnswer):
            book(quiet)
    with pytest.raises(NotCovered):
        run(talk(400, no("Out of range")).quote("a", "b"))
    for ours in (talk(401, {"message": "Invalid Key"}), talk(200, {"status": "success", "data": {"id": 1}})):
        with pytest.raises(NoAnswer):
            run(ours.quote("a", "b"))
    with pytest.raises(NotFound):
        run(talk(400, no("Order not found")).look({"reference": "r"}))
    with pytest.raises(NoAnswer):
        run(talk(200, {"status": "success", "data": {"reference": "other", "status": "success"}}).look({"reference": "r"}))
