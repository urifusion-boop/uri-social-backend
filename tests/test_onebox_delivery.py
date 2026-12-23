"""Onebox delivery: Uri's Chowdeck Relay account books riders; each business pays from a delivery balance
it has topped up with Uri. Uri never pays for a delivery it hasn't been paid for."""
import asyncio
import json

import httpx
import pytest
from bson import ObjectId
from mongomock_motor import AsyncMongoMockClient

from app.agents.catalog import indexes as catalog_indexes, items
from app.agents.delivery import balance, chowdeck, service
from app.agents.delivery.models import DeliveryError, JOBS
from app.agents.orders import indexes as order_indexes, service as orders
from app.agents.orders.models import ORDERS

W = "w1"


def run(c):
    return asyncio.run(c)


class FakeRelay:
    """Stands in for Chowdeck Relay: records every call."""

    def __init__(self, fee=150000, create_error=None, status="preparing"):
        self.fee, self.create_error, self.status = fee, create_error, status
        self.calls = []

    async def quote(self, pickup, dropoff):
        self.calls.append(("quote", pickup, dropoff))
        return {"fee_id": 777, "amount": self.fee}

    async def create(self, **kw):
        self.calls.append(("create", kw))
        if self.create_error:
            raise self.create_error
        return {"reference": "CD-123", "tracking_url": "https://track.example/CD-123", "status": "preparing",
                "delivery_pin": "4821", "price": self.fee}

    async def get(self, reference):
        self.calls.append(("get", reference))
        return {"reference": reference, "status": self.status, "tracking_url": "https://track.example/CD-123", "driver": {}}

    async def cancel(self, reference, reason):
        self.calls.append(("cancel", reference, reason))
        return {}


async def setup(paid=True, address="12 Allen Avenue, Ikeja, Lagos", top_up=500000):
    db = AsyncMongoMockClient()["t"]
    catalog_indexes.reset()
    order_indexes.reset()
    shoe = await items.create_item(db, W, {"name": "Air Max", "description": "Shoe", "item_type": "physical", "category": "shoes",
                                           "price": 45000, "initial_quantity": 5, "sku": "AM"}, "u")
    order = await orders.create_order(db, W, {
        "items": [{"item_id": shoe["_id"], "quantity": 1}],
        "customer": {"name": "Ada", "phone": "+2348012345678"},
        "delivery": {"method": "delivery", "recipient": "Ada", "phone": "+2348012345678", "address": address},
        "source": "onebox", "source_ref": str(ObjectId())}, "u")
    order = await orders.confirm(db, W, order["_id"], True, "u")
    if paid:
        order = await orders.record_payment(db, W, order["_id"], order["total"], "merchant_recorded", "u")
    await service.save_settings(db, W, {"enabled": True, "pickup_address": "7 Oba Dosumu, Ikeja, Lagos",
                                        "pickup_name": "Ada Shoes", "pickup_phone": "08099998888"})
    if top_up:
        await balance.credit(db, W, top_up, "topup", "seed")
    return db, order


# ── money rules ──────────────────────────────────────────────────────────────

def test_customer_price_adds_the_margin_and_rounds_up_to_whole_naira():
    assert service.customer_price(150000, 10) == 165000          # ₦1,500 + 10% = ₦1,650
    assert service.customer_price(123456, 10) == 135900          # ₦1,358.016 → ₦1,359
    assert service.customer_price(100000, 0) == 100000


def test_phone_numbers_go_to_chowdeck_as_11_digit_local_numbers():
    assert chowdeck.local_phone("+2348012345678") == "08012345678"
    assert chowdeck.local_phone("2348012345678") == "08012345678"
    assert chowdeck.local_phone("0801 234 5678") == "08012345678"
    with pytest.raises(DeliveryError):
        chowdeck.local_phone("12345")


def test_balance_credit_is_idempotent_and_debit_never_goes_below_zero():
    async def go():
        db = AsyncMongoMockClient()["t"]
        await balance.credit(db, W, 200000, "topup", "squad-1")
        await balance.credit(db, W, 200000, "topup", "squad-1")       # webhook + verify both fire
        assert await balance.get(db, W) == 200000
        with pytest.raises(DeliveryError) as e:
            await balance.debit(db, W, 250000, "charge", "job-1")
        assert e.value.reason == "low_balance"
        await balance.debit(db, W, 150000, "charge", "job-1")
        await balance.debit(db, W, 150000, "charge", "job-1")         # same booking: charged once
        assert await balance.get(db, W) == 50000
        rows = await balance.history(db, W)
        assert sum(r["amount"] for r in rows) == 50000
    run(go())


# ── quoting ──────────────────────────────────────────────────────────────────

def test_quote_prices_the_route_from_the_saved_pickup_with_the_margin():
    async def go():
        db, _ = await setup()
        relay = FakeRelay(fee=150000)
        q = await service.quote(db, W, "12 Allen Avenue, Ikeja", relay)
        assert q["price"] == 165000 and q["currency"] == "NGN"
        assert relay.calls == [("quote", "7 Oba Dosumu, Ikeja, Lagos", "12 Allen Avenue, Ikeja")]
    run(go())


def test_quote_needs_delivery_turned_on_with_a_pickup_address():
    async def go():
        db = AsyncMongoMockClient()["t"]
        with pytest.raises(DeliveryError) as e:
            await service.quote(db, W, "12 Allen Avenue", FakeRelay())
        assert e.value.reason == "not_set_up"
    run(go())


# ── booking ──────────────────────────────────────────────────────────────────

def test_booking_charges_the_balance_books_the_rider_and_tells_the_customer():
    async def go():
        db, order = await setup()
        relay = FakeRelay(fee=150000)
        job = await service.book(db, W, order["_id"], "u", relay)
        assert job["status"] == "preparing" and job["chowdeck_reference"] == "CD-123"
        assert job["charged"] == 165000
        assert await balance.get(db, W) == 500000 - 165000
        create = next(c[1] for c in relay.calls if c[0] == "create")
        assert create["fee_id"] == 777
        assert create["pickup_contact"] == {"name": "Ada Shoes", "phone": "08099998888"}
        assert create["dropoff_contact"] == {"name": "Ada", "phone": "08012345678"}
        fresh = await db[ORDERS].find_one({"_id": order["_id"]})
        assert fresh["fulfilment_status"] == "queued"          # booked isn't moved: picked up is "on the way"
        assert fresh["delivery"]["tracking_url"] == "https://track.example/CD-123"
        note = await db["order_notifications"].find_one({"kind": "delivery_booked"})
        assert "https://track.example/CD-123" in note["text"] and "4821" in note["text"]
    run(go())


def test_booking_with_too_little_balance_books_nothing():
    async def go():
        db, order = await setup(top_up=100000)
        relay = FakeRelay(fee=150000)
        with pytest.raises(DeliveryError) as e:
            await service.book(db, W, order["_id"], "u", relay)
        assert e.value.reason == "low_balance" and e.value.status == 402
        assert not any(c[0] == "create" for c in relay.calls)
        assert await balance.get(db, W) == 100000
        assert await db[JOBS].count_documents({"status": {"$ne": "failed"}}) == 0
    run(go())


def test_a_failed_chowdeck_booking_gives_the_money_back():
    async def go():
        db, order = await setup()
        relay = FakeRelay(create_error=chowdeck.ChowdeckError("Possible duplicate order", 400))
        with pytest.raises(DeliveryError):
            await service.book(db, W, order["_id"], "u", relay)
        assert await balance.get(db, W) == 500000
        assert (await db[JOBS].find_one({}))["status"] == "failed"
        assert (await db[ORDERS].find_one({"_id": order["_id"]}))["fulfilment_status"] == "queued"
    run(go())


def test_an_order_cannot_get_two_riders_at_once():
    async def go():
        db, order = await setup()
        await service.book(db, W, order["_id"], "u", FakeRelay())
        with pytest.raises(DeliveryError) as e:
            await service.book(db, W, order["_id"], "u", FakeRelay())
        assert e.value.reason == "already_booked"
        assert await balance.get(db, W) == 500000 - 165000
    run(go())


def test_booking_needs_a_delivery_address_on_the_order():
    async def go():
        db, order = await setup(address="")
        with pytest.raises(DeliveryError) as e:
            await service.book(db, W, order["_id"], "u", FakeRelay())
        assert e.value.reason == "no_address"
    run(go())


# ── tracking and cancelling ──────────────────────────────────────────────────

def test_a_delivered_order_is_marked_fulfilled():
    async def go():
        db, order = await setup()
        await service.book(db, W, order["_id"], "u", FakeRelay())
        job = await service.refresh(db, await db[JOBS].find_one({}), FakeRelay(status="success"))
        assert job["status"] == "success"
        assert (await db[ORDERS].find_one({"_id": order["_id"]}))["fulfilment_status"] == "fulfilled"
    run(go())


def test_picked_up_tells_the_customer_once():
    async def go():
        db, order = await setup()
        await service.book(db, W, order["_id"], "u", FakeRelay())
        for _ in range(2):
            await service.refresh(db, await db[JOBS].find_one({}), FakeRelay(status="in_transit"))
        notes = await db["order_notifications"].find({"text": {"$regex": "on its way"}}).to_list(10)
        assert len(notes) == 1 and "https://track.example/CD-123" in notes[0]["text"]
        assert (await db[ORDERS].find_one({"_id": order["_id"]}))["fulfilment_status"] == "on_the_way"
    run(go())


def test_a_delivery_chowdeck_rejects_marks_the_order_delivery_failed():
    async def go():
        db, order = await setup()
        await service.book(db, W, order["_id"], "u", FakeRelay())
        await service.refresh(db, await db[JOBS].find_one({}), FakeRelay(status="rejected"))
        assert (await db[ORDERS].find_one({"_id": order["_id"]}))["fulfilment_status"] == "delivery_failed"
    run(go())


def test_cancelling_before_pickup_refunds_the_balance():
    async def go():
        db, order = await setup()
        await service.book(db, W, order["_id"], "u", FakeRelay())
        relay = FakeRelay(status="awaiting_pickup")
        job = await service.cancel(db, W, order["_id"], "Customer changed their mind", "u", relay)
        assert job["status"] == "cancelled" and job["refunded"] == 165000
        assert ("cancel", "CD-123", "Customer changed their mind") in relay.calls
        assert await balance.get(db, W) == 500000
        again = await service.book(db, W, order["_id"], "u", FakeRelay())      # can book a new rider after
        assert again["status"] == "preparing"
    run(go())


def test_the_statement_marks_a_failed_booking_so_it_can_read_as_not_charged():
    async def go():
        db, order = await setup()
        with pytest.raises(DeliveryError):
            await service.book(db, W, order["_id"], "u", FakeRelay(create_error=chowdeck.ChowdeckError("Insufficient funds", 400)))
        rows = await service.statement(db, W)
        # A charge and its refund can land in the same millisecond, so their order between themselves isn't fixed.
        assert sorted((r["kind"], r.get("booking") or "") for r in rows) == [("charge", "failed"), ("refund", "failed"), ("topup", "")]
        refund = next(r for r in rows if r["kind"] == "refund")
        assert set(refund) == {"kind", "amount", "balance_after", "order_id", "created_at", "booking"}
    run(go())


def test_the_statement_shows_a_cancelled_rider_as_cancelled():
    async def go():
        db, order = await setup()
        await service.book(db, W, order["_id"], "u", FakeRelay())
        await service.cancel(db, W, order["_id"], "Changed plans", "u", FakeRelay(status="awaiting_pickup"))
        rows = await service.statement(db, W)
        assert sorted((r["kind"], r.get("booking")) for r in rows if r["kind"] != "topup") == [("charge", "cancelled"), ("refund", "cancelled")]
    run(go())


async def _cancelled_cleanly(db, order):
    job = await db[JOBS].find_one({})
    assert job["status"] == "cancelled" and not job.get("needs_review")
    assert (await db[ORDERS].find_one({"_id": order["_id"]}))["fulfilment_status"] != "delivery_failed"
    assert not await db["order_notifications"].find_one({"text": {"$regex": "problem delivering"}})
    assert await balance.get(db, W) == 500000


def test_a_status_check_that_read_the_booking_before_a_cancel_cannot_undo_it():
    # Staging, 23 Dec: the tracker (or Chowdeck's webhook) had loaded the booking, the business cancelled, then the
    # check heard "cancelled" from Chowdeck (read as rejected) and wrote it over ours: "Delivery failed" and a
    # "problem delivering" message to the customer for a rider the business had called off.
    async def go():
        db, order = await setup()
        await service.book(db, W, order["_id"], "u", FakeRelay())
        stale = await db[JOBS].find_one({})
        await service.cancel(db, W, order["_id"], "Changed plans", "u", FakeRelay(status="awaiting_pickup"))
        await service.refresh(db, stale, FakeRelay(status="rejected"))
        await _cancelled_cleanly(db, order)
    run(go())


def test_a_status_check_that_lands_while_chowdeck_is_cancelling_cannot_undo_it():
    async def go():
        db, order = await setup()
        await service.book(db, W, order["_id"], "u", FakeRelay())

        class Racing(FakeRelay):
            async def cancel(self, reference, reason):
                # Chowdeck's webhook arrives before our cancel call has returned.
                await service.refresh(db, await db[JOBS].find_one({}), FakeRelay(status="rejected"))
                return await super().cancel(reference, reason)

        await service.cancel(db, W, order["_id"], "Changed plans", "u", Racing(status="awaiting_pickup"))
        await _cancelled_cleanly(db, order)
    run(go())


def test_a_cancel_that_never_reached_chowdeck_leaves_the_rider_tracked():
    async def go():
        db, order = await setup()
        await service.book(db, W, order["_id"], "u", FakeRelay())

        class Down(FakeRelay):
            async def cancel(self, reference, reason):
                raise httpx.ConnectTimeout("timed out")

        with pytest.raises(Exception):
            await service.cancel(db, W, order["_id"], "Changed plans", "u", Down(status="awaiting_pickup"))
        moved = await service.refresh(db, await db[JOBS].find_one({}), FakeRelay(status="in_transit"))
        assert moved["status"] == "in_transit"
    run(go())


def test_cancelling_after_pickup_is_refused():
    async def go():
        db, order = await setup()
        await service.book(db, W, order["_id"], "u", FakeRelay())
        relay = FakeRelay(status="in_transit")
        with pytest.raises(DeliveryError) as e:
            await service.cancel(db, W, order["_id"], "Too late", "u", relay)
        assert e.value.reason == "picked_up"
        assert not any(c[0] == "cancel" for c in relay.calls)
    run(go())


# ── Chowdeck Relay client ────────────────────────────────────────────────────

def _relay_with(handler):
    return chowdeck.RelayClient("sk_test", "https://api.chowdeck.test",
                                transport=httpx.MockTransport(handler))


def test_relay_client_sends_address_strings_and_the_key():
    seen = {}

    def handler(request):
        seen["path"], seen["auth"] = request.url.path, request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"status": "success", "data": {"id": 18987, "total_amount": 210000}})

    q = run(_relay_with(handler).quote("7 Oba Dosumu", "12 Allen Avenue"))
    assert q == {"fee_id": 18987, "amount": 210000}
    assert seen["path"] == "/relay/delivery/fee" and seen["auth"] == "Bearer sk_test"
    assert seen["body"] == {"source_address_string": "7 Oba Dosumu", "destination_address_string": "12 Allen Avenue"}


def test_relay_client_create_body_and_answer():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"status": "success", "data": {
            "reference": "R1", "tracking_url": "https://t/R1", "status": "preparing", "delivery_pin": "1234", "delivery_price": 210000}})

    out = run(_relay_with(handler).create(fee_id=1, reference="uri-job-1", item_type="Shoes",
                                          pickup_contact={"name": "Shop", "phone": "08099998888"},
                                          dropoff_contact={"name": "Ada", "phone": "08012345678"}, note="Gate 2"))
    assert out == {"reference": "R1", "tracking_url": "https://t/R1", "status": "preparing", "delivery_pin": "1234", "price": 210000}
    body = seen["body"]
    assert body["fee_id"] == 1 and body["reference"] == "uri-job-1" and body["user_action"] == "sending"
    assert body["source_contact"]["phone"] == "08099998888" and body["destination_contact"]["name"] == "Ada"
    assert body["customer_delivery_note"] == "Gate 2"


def test_relay_contacts_carry_the_iso_country_code_chowdeck_asks_for():
    # Chowdeck Relay wants country_code as ISO 3166-1 alpha-2 ("NG"); "+234" makes it answer
    # "Invalid phone number" for every booking — seen on staging 2026-12-22.
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"status": "success", "data": {"reference": "R1"}})

    run(_relay_with(handler).create(fee_id=1, reference="r", item_type="x", pickup_contact={"name": "a", "phone": "08000000000"},
                                    dropoff_contact={"name": "b", "phone": "08000000001"}))
    assert seen["body"]["source_contact"]["country_code"] == "NG"
    assert seen["body"]["destination_contact"]["country_code"] == "NG"


def test_relay_client_turns_errors_into_chowdeck_errors():
    def handler(request):
        return httpx.Response(400, json={"status": "error", "message": "This delivery fee has expired"})

    with pytest.raises(chowdeck.ChowdeckError) as e:
        run(_relay_with(handler).create(fee_id=1, reference="r", item_type="x", pickup_contact={"name": "a", "phone": "08000000000"},
                                        dropoff_contact={"name": "b", "phone": "08000000001"}))
    assert e.value.status == 400 and "expired" in str(e.value)


# ── topping up the delivery balance through Squad ────────────────────────────

from app.agents.delivery.payments import DeliveryTopups  # noqa: E402

CREDS = {"api_url": "https://squad.test", "secret_key": "sk_squad", "mode": "live"}


def _squad(status="success"):
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, json.loads(request.content) if request.content else None))
        if request.url.path == "/transaction/initiate":
            return httpx.Response(200, json={"success": True, "data": {"checkout_url": "https://pay.test/x"}})
        return httpx.Response(200, json={"success": True, "data": {"transaction_status": status}})
    return httpx.MockTransport(handler), seen


def test_a_top_up_starts_a_squad_checkout_in_kobo_with_a_delivery_reference():
    async def go():
        db = AsyncMongoMockClient()["t"]
        transport, seen = _squad()
        out = await DeliveryTopups(db, transport, CREDS).start(W, 5000, "owner@shop.test")
        assert out["checkout_url"] == "https://pay.test/x" and out["reference"].startswith("UDELIV_")
        body = seen[0][2]
        assert body["amount"] == 500000 and body["transaction_ref"] == out["reference"]
    run(go())


def test_a_top_up_below_the_minimum_is_refused():
    async def go():
        db = AsyncMongoMockClient()["t"]
        transport, seen = _squad()
        with pytest.raises(DeliveryError) as e:
            await DeliveryTopups(db, transport, CREDS).start(W, 500, "owner@shop.test")
        assert e.value.reason == "too_small" and not seen
    run(go())


def test_a_paid_top_up_credits_once_whether_verify_or_webhook_lands_first():
    async def go():
        db = AsyncMongoMockClient()["t"]
        transport, _ = _squad("success")
        topups = DeliveryTopups(db, transport, CREDS)
        ref = (await topups.start(W, 5000, "owner@shop.test"))["reference"]
        assert (await topups.confirm(ref))["status"] == "completed"
        await topups.handle_webhook({"TransactionRef": ref, "Body": {"transaction_status": "Success"}})
        await topups.confirm(ref)
        assert await balance.get(db, W) == 500000
    run(go())


def test_an_unclear_squad_answer_leaves_the_top_up_pending():
    async def go():
        db = AsyncMongoMockClient()["t"]
        transport, _ = _squad("pending")
        topups = DeliveryTopups(db, transport, CREDS)
        ref = (await topups.start(W, 5000, "owner@shop.test"))["reference"]
        assert (await topups.confirm(ref))["status"] == "pending"
        assert await balance.get(db, W) == 0
    run(go())


def test_a_paid_top_up_nobody_confirmed_is_credited_when_the_balance_is_shown():
    # Staging 23 Dec: Squad sent the owner back to a fresh page that had forgotten the reference, and no webhook came.
    async def go():
        db = AsyncMongoMockClient()["t"]
        transport, seen = _squad("success")
        topups = DeliveryTopups(db, transport, CREDS)
        ref = (await topups.start(W, 7000, "owner@shop.test"))["reference"]
        other = (await topups.start("someone-else", 7000, "x@shop.test"))["reference"]
        await topups.catch_up(W)
        assert await balance.get(db, W) == 700000 and await balance.get(db, "someone-else") == 0
        asked = [path for _, path, _ in seen if path.startswith("/transaction/verify/")]
        assert asked == [f"/transaction/verify/{ref}"] and other not in asked
        await topups.catch_up(W)                                       # already credited: not asked again
        assert len([p for _, p, _ in seen if p.startswith("/transaction/verify/")]) == 1
        assert await balance.get(db, W) == 700000
    run(go())


def test_catching_up_on_a_still_waiting_top_up_is_spaced_out_and_survives_squad_errors():
    async def go():
        db = AsyncMongoMockClient()["t"]
        transport, seen = _squad("pending")
        topups = DeliveryTopups(db, transport, CREDS)
        await topups.start(W, 5000, "owner@shop.test")
        await topups.catch_up(W)
        await topups.catch_up(W)                                       # straight away again: not asked twice
        assert len([p for _, p, _ in seen if p.startswith("/transaction/verify/")]) == 1

        def broken(request):
            if request.url.path == "/transaction/initiate":
                return httpx.Response(200, json={"success": True, "data": {"checkout_url": "https://pay.test/y"}})
            raise httpx.ConnectTimeout("down")
        flaky = DeliveryTopups(db, httpx.MockTransport(broken), CREDS)
        await flaky.start("w2", 5000, "owner@shop.test")
        await flaky.catch_up("w2")                                     # no exception
        assert await balance.get(db, "w2") == 0
    run(go())


def test_the_background_check_credits_every_shops_paid_top_ups():
    async def go():
        db = AsyncMongoMockClient()["t"]
        transport, _ = _squad("success")
        topups = DeliveryTopups(db, transport, CREDS)
        await topups.start(W, 7000, "owner@shop.test")
        await topups.start("w2", 2000, "x@shop.test")
        assert await topups.catch_up() == 2
        assert (await balance.get(db, W), await balance.get(db, "w2")) == (700000, 200000)
        assert await topups.catch_up() == 0                            # nothing left waiting
    run(go())


def test_an_abandoned_page_is_not_final_and_a_later_payment_still_counts():
    async def go():
        db = AsyncMongoMockClient()["t"]
        said = {"status": "abandoned"}

        def handler(request):
            if request.url.path == "/transaction/initiate":
                return httpx.Response(200, json={"success": True, "data": {"checkout_url": "https://pay.test/x"}})
            return httpx.Response(200, json={"success": True, "data": {"transaction_status": said["status"]}})
        topups = DeliveryTopups(db, httpx.MockTransport(handler), CREDS)
        ref = (await topups.start(W, 7000, "owner@shop.test"))["reference"]
        assert (await topups.confirm(ref))["status"] == "pending"
        said["status"] = "success"
        await db["delivery_topups"].update_one({"_id": ref}, {"$unset": {"checked_at": 1}})
        await topups.catch_up()
        assert await balance.get(db, W) == 700000
    run(go())


def test_an_older_waiting_top_up_is_asked_about_every_half_hour_not_every_pass():
    from datetime import timedelta as td
    from app.agents.delivery import payments as pay_mod

    async def go():
        db = AsyncMongoMockClient()["t"]
        transport, seen = _squad("pending")
        topups = DeliveryTopups(db, transport, CREDS)
        ref = (await topups.start(W, 5000, "owner@shop.test"))["reference"]
        two_hours_ago = pay_mod.utcnow() - td(hours=2)
        await db["delivery_topups"].update_one({"_id": ref}, {"$set": {"created_at": two_hours_ago,
                                                                         "checked_at": pay_mod.utcnow() - td(minutes=5)}})
        assert await topups.catch_up() == 0
        await db["delivery_topups"].update_one({"_id": ref}, {"$set": {"checked_at": pay_mod.utcnow() - td(minutes=31)}})
        assert await topups.catch_up() == 1
        old = pay_mod.utcnow() - td(days=8)
        await db["delivery_topups"].update_one({"_id": ref}, {"$set": {"created_at": old}, "$unset": {"checked_at": 1}})
        assert await topups.catch_up() == 0                            # older than a week: left alone
    run(go())


def test_another_business_cannot_confirm_someone_elses_top_up():
    async def go():
        db = AsyncMongoMockClient()["t"]
        transport, _ = _squad("success")
        topups = DeliveryTopups(db, transport, CREDS)
        ref = (await topups.start(W, 5000, "owner@shop.test"))["reference"]
        assert (await topups.confirm(ref, business_id="someone-else"))["status"] == "not_found"
        assert await balance.get(db, W) == 0
    run(go())


def test_the_shared_squad_webhook_can_tell_delivery_top_ups_from_ad_top_ups():
    from app.agents.delivery.payments import is_delivery_payment
    assert is_delivery_payment({"TransactionRef": "UDELIV_w1_abc"})
    assert is_delivery_payment({"transaction_ref": "UDELIV_w1_abc"})
    assert not is_delivery_payment({"TransactionRef": "JANEADS_w1_abc"})
    assert not is_delivery_payment({})


def test_uri_hears_when_its_own_chowdeck_wallet_runs_low():
    class Wallet(FakeRelay):
        def __init__(self, kobo):
            super().__init__()
            self.kobo = kobo

        async def wallet_balance(self):
            return self.kobo

    async def go():
        alerts = []
        assert await service.check_wallet(Wallet(1_000_000), 2_000_000, alerts.append) is True
        assert "₦10,000" in alerts[0]
        assert await service.check_wallet(Wallet(5_000_000), 2_000_000, alerts.append) is False
        assert len(alerts) == 1
    run(go())


def test_tracking_moves_every_active_delivery_along():
    async def go():
        db, order = await setup()
        await service.book(db, W, order["_id"], "u", FakeRelay())
        assert await service.poll_active(db, FakeRelay(status="success")) == 1
        assert (await db[ORDERS].find_one({"_id": order["_id"]}))["status"] == "completed"
        assert await service.poll_active(db, FakeRelay(status="success")) == 0
    run(go())


def test_a_lost_connection_that_still_booked_a_rider_is_kept_not_refunded():
    class Flaky(FakeRelay):
        async def get(self, reference):
            self.calls.append(("get", reference))
            return {"reference": reference, "status": "preparing", "tracking_url": "https://track.example/late", "driver": {}}

    async def go():
        db, order = await setup()
        relay = Flaky(create_error=chowdeck.ChowdeckError("Couldn't reach Chowdeck: timed out", 0))
        job = await service.book(db, W, order["_id"], "u", relay)
        assert job["status"] == "preparing" and job["tracking_url"] == "https://track.example/late"
        assert await balance.get(db, W) == 500000 - 165000
        assert relay.calls[-1][0] == "get" and relay.calls[-1][1].startswith("uri-")
    run(go())


def test_a_lost_connection_with_no_booking_on_chowdecks_side_is_refunded():
    class Gone(FakeRelay):
        async def get(self, reference):
            raise chowdeck.ChowdeckError("Delivery not found", 404)

    async def go():
        db, order = await setup()
        with pytest.raises(DeliveryError):
            await service.book(db, W, order["_id"], "u", Gone(create_error=chowdeck.ChowdeckError("timed out", 0)))
        assert await balance.get(db, W) == 500000
    run(go())


# ── cancelling the order ─────────────────────────────────────────────────────

def test_cancelling_the_order_calls_the_rider_off_and_refunds_the_balance(monkeypatch):
    async def go():
        db, order = await setup()
        relay = FakeRelay(fee=150000)
        monkeypatch.setattr(chowdeck, "default_client", lambda: relay)
        await service.book(db, W, order["_id"], "u", relay)
        done = await orders.cancel(db, W, order["_id"], "Customer changed their mind", "u")
        assert done["status"] == "cancelled" and ("cancel", "CD-123", "Customer changed their mind") in relay.calls
        assert await balance.get(db, W) == 500000 and not await service.active_job(db, W, order["_id"])
    run(go())


def test_once_the_rider_has_it_the_order_is_not_cancelled(monkeypatch):
    async def go():
        db, order = await setup()
        relay = FakeRelay(fee=150000)
        monkeypatch.setattr(chowdeck, "default_client", lambda: relay)
        await service.book(db, W, order["_id"], "u", relay)
        relay.status = "in_transit"
        with pytest.raises(orders.OrderError) as e:
            await orders.cancel(db, W, order["_id"], "Too slow", "u")
        assert e.value.status == 409 and (await db[ORDERS].find_one({"_id": order["_id"]}))["status"] != "cancelled"
    run(go())


def test_an_order_with_no_rider_cancels_as_before():
    async def go():
        db, order = await setup()
        assert (await orders.cancel(db, W, order["_id"], "No", "u"))["status"] == "cancelled"
    run(go())


def test_a_refused_top_up_says_why_squad_refused_it():
    def handler(request):
        return httpx.Response(400, json={"success": False, "message": "Merchant is not active"})

    async def go():
        db = AsyncMongoMockClient()["t"]
        with pytest.raises(DeliveryError) as e:
            await DeliveryTopups(db, httpx.MockTransport(handler), CREDS).start(W, 5000, "owner@shop.test")
        assert e.value.reason == "squad_failed" and "Merchant is not active" in str(e.value.detail)
    run(go())
