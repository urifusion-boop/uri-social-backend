"""Rider tracking against Chowdeck's real wording: both status name sets, the webhook, and one server copy a round."""
import hashlib
import hmac
import json

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agents.delivery import chowdeck, router as delivery_router, service
from app.agents.delivery.models import JOBS
from app.agents.orders.models import ORDERS
from tests.test_onebox_delivery import W, FakeRelay, run, setup


def relay_answering(status):
    """The real client, with Chowdeck's answer faked at the HTTP level."""
    def handler(request):
        return httpx.Response(200, json={"status": "success", "data": {"status": status, "tracking_url": "https://t/x"}})
    return chowdeck.RelayClient("sk_test_x", "https://api.chowdeck.com", transport=httpx.MockTransport(handler))


def test_both_sets_of_status_names_move_the_order():
    for raw, want in (("picked", "on_the_way"), ("arrived", "on_the_way"), ("in_transit", "on_the_way"),
                      ("completed", "fulfilled"), ("success", "fulfilled")):
        async def go():
            db, order = await setup()
            await service.book(db, W, order["_id"], "u", FakeRelay())
            await service.refresh(db, await db[JOBS].find_one({}), relay_answering(raw))
            return (await db[ORDERS].find_one({"_id": order["_id"]}))["fulfilment_status"]
        assert run(go()) == want, raw


def test_cancelled_by_chowdeck_is_a_failed_delivery_and_unknown_words_change_nothing():
    async def go():
        db, order = await setup()
        await service.book(db, W, order["_id"], "u", FakeRelay())
        job = await service.refresh(db, await db[JOBS].find_one({}), relay_answering("something_new"))
        assert job["status"] == "preparing"
        job = await service.refresh(db, job, relay_answering("cancelled"))
        assert job["status"] == "rejected" and job.get("needs_review")
        assert (await db[ORDERS].find_one({"_id": order["_id"]}))["fulfilment_status"] == "delivery_failed"
    run(go())


def _app(db, monkeypatch, relay, secret=""):
    app = FastAPI()
    app.include_router(delivery_router.router)
    app.dependency_overrides[delivery_router._db] = lambda: db
    monkeypatch.setattr(delivery_router, "default_client", lambda: relay)
    monkeypatch.setattr("app.core.config.settings.CHOWDECK_WEBHOOK_SECRET", secret, raising=False)
    monkeypatch.setattr("app.core.config.settings.CHOWDECK_API_KEY", "sk_live_x", raising=False)
    return TestClient(app)


def test_the_webhook_reads_the_delivery_back_from_chowdeck(monkeypatch):
    db, order = run(setup())
    run(service.book(db, W, order["_id"], "u", FakeRelay()))
    client = _app(db, monkeypatch, FakeRelay(status="in_transit"))
    body = {"category": "ORDER_PICKED_UP", "description": "x", "payload": {"reference": "CD-123", "status": "completed"}}
    res = client.post("/delivery/webhooks/chowdeck", json=body)
    assert res.status_code == 200 and res.json()["result"] == "in_transit", "Chowdeck's API wins over the body"
    assert run(db[ORDERS].find_one({"_id": order["_id"]}))["fulfilment_status"] == "on_the_way"
    assert client.post("/delivery/webhooks/chowdeck", json={"payload": {"reference": "nope"}}).json()["result"] == "unknown"


def test_with_a_secret_only_signed_calls_count(monkeypatch):
    db, order = run(setup())
    run(service.book(db, W, order["_id"], "u", FakeRelay()))
    client = _app(db, monkeypatch, FakeRelay(status="success"), secret="whsec")
    raw = json.dumps({"payload": {"reference": "CD-123"}}).encode()
    assert client.post("/delivery/webhooks/chowdeck", content=raw, headers={"x-chowdeck-signature": "bad"}).status_code == 401
    sig = hmac.new(b"whsec", raw, hashlib.sha256).hexdigest()
    res = client.post("/delivery/webhooks/chowdeck", content=raw, headers={"x-chowdeck-signature": sig, "content-type": "application/json"})
    assert res.status_code == 200 and res.json()["result"] == "success"


def test_only_one_server_copy_takes_each_round():
    async def go():
        db, _ = await setup()
        got = [await service.lease(db, "tracker:poll", 100) for _ in range(4)]
        assert got == [True, False, False, False]
    run(go())


def test_a_test_key_always_goes_to_chowdecks_sandbox():
    assert chowdeck.base_url_for("sk_test_abc") == "https://console-api.chowdeck.com"
    assert chowdeck.base_url_for("sk_test_abc", "https://api.chowdeck.com") == "https://console-api.chowdeck.com"
    assert chowdeck.base_url_for("sk_live_abc") == "https://api.chowdeck.com"
    assert chowdeck.base_url_for("sk_test_abc", "https://other.example") == "https://other.example"


def test_with_a_test_key_the_key_signs_the_webhook(monkeypatch):
    db, order = run(setup())
    run(service.book(db, W, order["_id"], "u", FakeRelay()))
    client = _app(db, monkeypatch, FakeRelay(status="success"))
    monkeypatch.setattr("app.core.config.settings.CHOWDECK_API_KEY", "sk_test_k", raising=False)
    raw = json.dumps({"payload": {"reference": "CD-123"}}).encode()
    assert client.post("/delivery/webhooks/chowdeck", content=raw, headers={"x-chowdeck-signature": "bad"}).status_code == 401
    sig = hmac.new(b"sk_test_k", raw, hashlib.sha256).hexdigest()
    assert client.post("/delivery/webhooks/chowdeck", content=raw, headers={"x-chowdeck-signature": sig}).json()["result"] == "success"
