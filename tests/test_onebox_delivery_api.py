"""Delivery API: business-scoped, managers change settings and spend the balance, money moves only server-side."""
import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

from app.agents.catalog import indexes as catalog_indexes
from app.agents.catalog.router import router as catalog_router
from app.agents.delivery import balance
from app.agents.delivery import router as delivery_api
from app.agents.orders import indexes as order_indexes
from app.agents.orders.router import router as orders_router
from app.dependencies import get_active_brand_context, get_db_dependency
from tests.test_onebox_delivery import FakeRelay

SETTINGS = {"enabled": True, "pickup_address": "7 Oba Dosumu, Ikeja, Lagos", "pickup_name": "Ada Shoes", "pickup_phone": "08099998888"}


@pytest.fixture()
def env():
    db = AsyncMongoMockClient()["t"]
    catalog_indexes.reset()
    order_indexes.reset()
    app = FastAPI()
    for r in (catalog_router, orders_router, delivery_api.router):
        app.include_router(r)
    who = {"user_id": "u1", "brand_id": "b1", "agency_id": None}
    relay = FakeRelay(fee=150000)
    app.dependency_overrides[get_db_dependency] = lambda: db
    app.dependency_overrides[get_active_brand_context] = lambda: who
    app.dependency_overrides[delivery_api.relay_client] = lambda: relay
    with TestClient(app) as client:
        client.who, client.db, client.relay = who, db, relay
        yield client
    catalog_indexes.reset()
    order_indexes.reset()


def _order(client, address="12 Allen Avenue, Ikeja"):
    item = client.post("/catalog/items", json={"name": "Air Max", "description": "Shoe", "item_type": "physical",
                                               "category": "footwear", "price": 45000, "initial_quantity": 2, "sku": "AM-1"}).json()
    order = client.post("/orders", json={"items": [{"item_id": item["id"], "quantity": 1}],
                                         "customer": {"name": "Ada", "phone": "+2348012345678"},
                                         "delivery": {"method": "delivery", "address": address}}).json()
    client.post(f"/orders/{order['id']}/confirm", json={"customer_accepted": True})
    return order["id"]


def test_settings_round_trip_and_balance_starts_at_zero(env):
    assert env.get("/delivery/settings").json()["enabled"] is False
    res = env.put("/delivery/settings", json=SETTINGS)
    assert res.status_code == 200 and res.json()["pickup_phone"] == "08099998888"
    assert env.get("/delivery/balance").json() == {"balance": 0, "currency": "NGN", "history": [], "margin_pct": 10}


def test_staff_cannot_change_delivery_settings_or_book(env, monkeypatch):
    async def not_admin(*a, **k):
        return False
    monkeypatch.setattr("app.services.AgencyService.AgencyService.is_agency_admin", not_admin)
    env.who["agency_id"] = "a1"
    assert env.put("/delivery/settings", json=SETTINGS).status_code == 403
    assert env.post("/delivery/orders/x/book").status_code == 403


def test_quote_shows_the_price_the_business_will_pay(env):
    env.put("/delivery/settings", json=SETTINGS)
    res = env.post("/delivery/quote", json={"address": "12 Allen Avenue, Ikeja"})
    assert res.status_code == 200
    body = res.json()
    assert body["price"] == 165000 and "chowdeck_amount" not in body and "fee_id" not in body


def test_book_then_cancel_through_the_api(env):
    env.put("/delivery/settings", json=SETTINGS)
    asyncio.run(balance.credit(env.db, "b1", 500000, "topup", "seed"))
    order_id = _order(env)
    res = env.post(f"/delivery/orders/{order_id}/book")
    assert res.status_code == 200, res.text
    assert res.json()["tracking_url"] == "https://track.example/CD-123" and res.json()["price"] == 165000
    assert env.get(f"/delivery/orders/{order_id}").json()["status"] == "preparing"
    env.relay.status = "awaiting_pickup"
    res = env.post(f"/delivery/orders/{order_id}/cancel", json={"reason": "Customer not home"})
    assert res.status_code == 200 and res.json()["status"] == "cancelled"
    assert env.get("/delivery/balance").json()["balance"] == 500000


def test_booking_without_a_shop_balance_still_books(env):
    # The shop prepaid balance is retired: booking no longer needs one (Uri pays the rider from its wallet).
    env.put("/delivery/settings", json=SETTINGS)
    order_id = _order(env)
    res = env.post(f"/delivery/orders/{order_id}/book")
    assert res.status_code == 200 and res.json()["status"] in ("preparing", "booking", "pending")


def test_another_business_cannot_book_my_order(env):
    env.put("/delivery/settings", json=SETTINGS)
    order_id = _order(env)
    env.who["brand_id"] = "b2"
    assert env.post(f"/delivery/orders/{order_id}/book").status_code == 404


def test_sandbox_test_credit_adds_an_adjustment(env, monkeypatch):
    monkeypatch.setattr("app.core.config.settings.SQUAD_MODE", "sandbox")
    res = env.post("/delivery/balance/test-credit", json={"amount_ngn": 10000})
    assert res.status_code == 200, res.text
    assert res.json()["balance"] == 1000000
    body = env.get("/delivery/balance").json()
    assert body["balance"] == 1000000
    assert [(h["kind"], h["amount"]) for h in body["history"]] == [("adjustment", 1000000)]


def test_test_credit_is_refused_when_squad_is_live(env, monkeypatch):
    monkeypatch.setattr("app.core.config.settings.SQUAD_MODE", "live")
    assert env.post("/delivery/balance/test-credit", json={"amount_ngn": 10000}).status_code == 404
    assert env.get("/delivery/balance").json()["balance"] == 0


def test_test_credit_needs_a_sensible_amount(env, monkeypatch):
    monkeypatch.setattr("app.core.config.settings.SQUAD_MODE", "sandbox")
    for bad in (0, -5, "10000", 100001, True):
        assert env.post("/delivery/balance/test-credit", json={"amount_ngn": bad}).status_code == 400, bad
    assert env.get("/delivery/balance").json()["balance"] == 0


def test_staff_cannot_add_test_credit(env, monkeypatch):
    monkeypatch.setattr("app.core.config.settings.SQUAD_MODE", "sandbox")

    async def not_admin(*a, **k):
        return False
    monkeypatch.setattr("app.services.AgencyService.AgencyService.is_agency_admin", not_admin)
    env.who["agency_id"] = "a1"
    assert env.post("/delivery/balance/test-credit", json={"amount_ngn": 10000}).status_code == 403
