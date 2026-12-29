"""Uri's delivery margin (its markup on Chowdeck's price) is set by a platform admin and read live, so a
pricing change needs no deploy. Until an admin sets one, it stays the built-in 10% it has always been."""
import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

from app.agents.delivery import service
from app.agents.delivery.models import CONFIG, DeliveryError
from app.routers import admin_router

W = "w1"


def run(c):
    return asyncio.get_event_loop().run_until_complete(c)


class FakeRelay:
    def __init__(self, fee=150000):
        self.fee = fee

    async def quote(self, pickup, dropoff):
        return {"fee_id": 7, "amount": self.fee}


def _ready_db():
    db = AsyncMongoMockClient()["t_margin"]
    run(service.save_settings(db, W, {"enabled": True, "pickup_address": "7 Oba Dosumu, Ikeja, Lagos",
                                      "pickup_name": "Shop", "pickup_phone": "08099998888"}))
    return db


# ── the default stays 10% ─────────────────────────────────────────────────────

def test_default_margin_is_ten_until_an_admin_sets_one():
    db = _ready_db()
    assert run(service.margin_pct(db)) == 10
    cfg = run(service.get_delivery_config(db))
    assert cfg["margin_pct"] == 10 and cfg["default_margin_pct"] == 10 and cfg["is_custom"] is False


# ── an admin sets it and quotes change at once, no deploy ─────────────────────

def test_setting_the_margin_changes_the_next_quote():
    db = _ready_db()
    cfg = run(service.set_delivery_margin(db, 20, "admin@uri.test"))
    assert cfg["margin_pct"] == 20 and cfg["is_custom"] is True and cfg["updated_by"] == "admin@uri.test"
    assert run(service.margin_pct(db)) == 20

    q = run(service.quote(db, W, "12 Allen Avenue, Ikeja, Lagos", FakeRelay(fee=150000)))
    assert q["price"] == 180000          # ₦1,500 + 20%
    assert q["chowdeck_amount"] == 150000  # Chowdeck's own price is untouched


def test_a_fractional_margin_is_allowed():
    db = _ready_db()
    run(service.set_delivery_margin(db, 12.5, "a"))
    assert run(service.margin_pct(db)) == 12.5
    assert service.customer_price(100000, run(service.margin_pct(db))) == 112500


def test_margin_can_be_set_back_to_zero():
    db = _ready_db()
    run(service.set_delivery_margin(db, 0, "a"))
    assert run(service.margin_pct(db)) == 0
    assert run(service.get_delivery_config(db))["is_custom"] is True


@pytest.mark.parametrize("bad", [-1, 101, "abc", None])
def test_a_bad_margin_is_refused_and_the_old_value_stands(bad):
    db = _ready_db()
    run(service.set_delivery_margin(db, 15, "a"))
    with pytest.raises(DeliveryError):
        run(service.set_delivery_margin(db, bad, "a"))
    assert run(service.margin_pct(db)) == 15     # the bad write never landed
    assert run(db[CONFIG].count_documents({})) == 1


# ── the admin endpoints are wired and admin-guarded ───────────────────────────

def _admin_client():
    db = _ready_db()
    app = FastAPI()
    app.include_router(admin_router.router)
    app.dependency_overrides[admin_router.get_db] = lambda: db
    app.dependency_overrides[admin_router.verify_admin] = lambda: {"claims": {"email": "admin@uri.test"}}
    return TestClient(app), db


def test_admin_get_and_put_round_trip():
    client, _ = _admin_client()
    assert client.get("/api/admin/delivery/config").json()["margin_pct"] == 10

    out = client.put("/api/admin/delivery/config", json={"margin_pct": 18})
    assert out.status_code == 200 and out.json()["margin_pct"] == 18 and out.json()["updated_by"] == "admin@uri.test"
    assert client.get("/api/admin/delivery/config").json() == {**out.json()}


def test_admin_put_rejects_out_of_range():
    client, _ = _admin_client()
    assert client.put("/api/admin/delivery/config", json={"margin_pct": 150}).status_code == 422
    assert client.put("/api/admin/delivery/config", json={"margin_pct": -5}).status_code == 422
    assert client.get("/api/admin/delivery/config").json()["margin_pct"] == 10
