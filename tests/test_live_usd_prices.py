"""
Plans' dollar prices follow the live exchange rate (app/services/fx_rate.py).

Reported 2026-12-02: after the Nov pricing update doubled the naira prices, the billing page still
showed the old $12 / $20 / $30. Now each plan's dollar price is its naira price at the live rate, in
whole dollars, and the checkout charges exactly what the page shows. The rate is read at most once a
day; prices only move on a real change; a wild reading is held back and the admins are alerted.
"""
import asyncio
from datetime import datetime, timedelta

import pytest
from mongomock_motor import AsyncMongoMockClient

from app.services import fx_rate
from app.services.SubscriptionService import SubscriptionService

T0 = datetime(2026, 12, 2, 9, 0)


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def _db():
    return AsyncMongoMockClient()["test_live_usd"]


class Feed:
    """Stands in for the rate source; records how often it was asked."""

    def __init__(self, *rates):
        self.rates, self.calls = list(rates), 0

    async def __call__(self):
        self.calls += 1
        r = self.rates.pop(0) if len(self.rates) > 1 else self.rates[0]
        if isinstance(r, Exception):
            raise r
        return r


def _service(db):
    svc = SubscriptionService()
    svc._db = db
    _run(svc.subscription_tiers_collection.insert_many(
        [t.dict(exclude_none=True) for t in svc.default_tiers()]))
    return svc


@pytest.fixture(autouse=True)
def _no_premium(monkeypatch, request):
    if "premium" not in request.node.name:  # the other tests check the conversion and guard rails alone
        monkeypatch.setattr(fx_rate, "USD_PREMIUM", 0.0)


def _usd(svc):
    return {t.tier_id: t.price_usd_monthly for t in _run(svc.get_all_tiers())}


def test_dollar_prices_are_the_naira_prices_at_the_live_rate(monkeypatch):
    monkeypatch.setattr(fx_rate, "fetch_live", Feed(1500.0))
    svc = _service(_db())
    tiers = {t.tier_id: t for t in _run(svc.get_all_tiers())}
    assert {k: tiers[k].price_usd_monthly for k in ("starter", "growth", "pro", "agency")} == \
        {"starter": 20, "growth": 30, "pro": 50, "agency": 80}
    # Multi-month keeps the 5% discount, in dollars too.
    assert (tiers["starter"].price_usd_3months, tiers["starter"].price_usd_12months) == (57, 228)
    # Custom credits are bought in naira only: left as stored.
    assert tiers["custom"].price_usd_monthly is None


def test_dollar_payers_pay_a_premium_over_the_naira_price(monkeypatch):
    monkeypatch.setattr(fx_rate, "fetch_live", Feed(1366.70))  # the real reading on 2026-12-02
    svc = _service(_db())
    tiers = {t.tier_id: t for t in _run(svc.get_all_tiers())}
    assert {k: t.price_usd_monthly for k, t in tiers.items()} == \
        {"starter": 26, "growth": 38, "pro": 64, "agency": 101, "custom": None}
    for t in tiers.values():
        if t.tier_id != "custom":  # always at least the conversion + 15%
            assert t.price_usd_monthly >= t.price_ngn_monthly / 1366.70 * 1.15
    # The naira prices are untouched.
    assert {k: t.price_ngn_monthly for k, t in tiers.items() if k != "custom"} == \
        {"starter": 30000, "growth": 45000, "pro": 75000, "agency": 120000}
    # A round conversion isn't pushed up an extra dollar by float noise: $20 + 15% is $23.
    assert fx_rate.usd_price(30000, 1500) == 23


def test_the_checkout_charges_what_the_page_shows(monkeypatch):
    monkeypatch.setattr(fx_rate, "fetch_live", Feed(1480.0))
    svc = _service(_db())
    shown = {t.tier_id: t for t in _run(svc.get_all_tiers())}["growth"]
    charged = _run(svc.validate_tier_purchase("u1", "growth"))["tier"]  # what PaymentService prices from
    assert charged.price_usd_monthly == shown.price_usd_monthly == fx_rate.usd_price(45000, 1480.0)
    assert svc.calculate_price(charged.price_usd_monthly, "6_months") == shown.price_usd_6months


def test_the_rate_is_read_at_most_once_a_day():
    db, feed = _db(), Feed(1500.0)
    fx_rate.fetch_live, original = feed, fx_rate.fetch_live
    try:
        _run(fx_rate.usd_rate(db, T0))
        _run(fx_rate.usd_rate(db, T0 + timedelta(hours=23)))
        assert feed.calls == 1
        _run(fx_rate.usd_rate(db, T0 + timedelta(hours=24)))
        assert feed.calls == 2
    finally:
        fx_rate.fetch_live = original


def test_prices_only_move_on_a_real_change(monkeypatch):
    db = _db()
    monkeypatch.setattr(fx_rate, "fetch_live", Feed(1500.0, 1530.0, 1580.0))
    assert _run(fx_rate.usd_rate(db, T0)) == 1500.0
    # +2%: recorded as the latest reading, but prices stay put.
    assert _run(fx_rate.usd_rate(db, T0 + timedelta(days=1))) == 1500.0
    assert _run(db[fx_rate.COLLECTION].find_one({}))["live_rate"] == 1530.0
    # +5.3% from what prices use: prices follow.
    assert _run(fx_rate.usd_rate(db, T0 + timedelta(days=2))) == 1580.0


def test_when_the_source_is_down_the_last_rate_stays(monkeypatch):
    db = _db()
    monkeypatch.setattr(fx_rate, "fetch_live", Feed(1500.0, RuntimeError("down")))
    _run(fx_rate.usd_rate(db, T0))
    assert _run(fx_rate.usd_rate(db, T0 + timedelta(days=1))) == 1500.0
    # And it doesn't hammer the source: the next try waits an hour.
    feed = Feed(1500.0)
    monkeypatch.setattr(fx_rate, "fetch_live", feed)
    _run(fx_rate.usd_rate(db, T0 + timedelta(days=1, minutes=30)))
    assert feed.calls == 0


def test_with_no_rate_ever_read_the_default_is_used(monkeypatch):
    monkeypatch.setattr(fx_rate, "fetch_live", Feed(RuntimeError("down")))
    svc = _service(_db())
    assert _usd(svc)["starter"] == fx_rate.usd_price(30000, fx_rate.DEFAULT_NGN_PER_USD)


def test_a_wild_jump_is_held_back_until_a_second_reading_confirms_it(monkeypatch):
    db = _db()
    monkeypatch.setattr(fx_rate, "fetch_live", Feed(1500.0, 2100.0, 2110.0))
    _run(fx_rate.usd_rate(db, T0))
    # +40% overnight: not used, admins alerted.
    assert _run(fx_rate.usd_rate(db, T0 + timedelta(days=1))) == 1500.0
    alert = _run(db["platform_alerts"].find_one({"kind": fx_rate.ALERT_KIND}))
    assert alert and "2,100.00" in alert["detail"]
    # The next reading agrees: it's a real devaluation, prices follow.
    assert _run(fx_rate.usd_rate(db, T0 + timedelta(days=1, hours=2))) == 2110.0


def test_an_impossible_reading_is_refused(monkeypatch):
    db = _db()
    monkeypatch.setattr(fx_rate, "fetch_live", Feed(1500.0, 1.5))
    _run(fx_rate.usd_rate(db, T0))
    assert _run(fx_rate.usd_rate(db, T0 + timedelta(days=1))) == 1500.0
    assert _run(db["platform_alerts"].find_one({"kind": fx_rate.ALERT_KIND}))


# ── Custom credits in dollars (2026-12-02: the box only ever showed naira) ──

class _Squad:
    """Stands in for Squad's checkout API; records what we asked it to charge."""

    def __init__(self):
        self.sent = []

    def __call__(self, *a, **kw):
        squad = self

        class Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, json=None, **kw):
                squad.sent.append(json)

                class R:
                    status_code = 200

                    def json(self_inner):
                        return {"success": True, "data": {"checkout_url": "https://squad/checkout"}}
                return R()
        return Client()


def _checkout(monkeypatch, quantity, currency):
    from app.services import PaymentService as PS
    db = _db()
    svc = _service(db)
    monkeypatch.setattr(PS, "subscription_service", svc)
    pay = PS.PaymentService()
    pay._db = db
    squad = _Squad()
    monkeypatch.setattr(PS.httpx, "AsyncClient", squad)

    async def creds():
        return {"secret_key": "sk", "public_key": "pk", "api_url": "https://squad", "mode": "sandbox"}
    monkeypatch.setattr(pay, "_get_squad_credentials", creds)
    out = _run(pay.initialize_custom_credit_payment("u1", "a@b.c", quantity, currency=currency))
    stored = _run(db["payment_transactions"].find_one({}))
    return svc, out, squad.sent[0], stored


def test_custom_credits_have_a_dollar_price_with_the_same_premium(monkeypatch):
    monkeypatch.setattr(fx_rate, "fetch_live", Feed(1366.70))
    custom = {t.tier_id: t for t in _run(_service(_db()).get_all_tiers())}["custom"]
    assert custom.price_usd_per_credit == round(667 / 1366.70 * 1.15, 4)  # $0.5612
    assert custom.price_ngn_monthly == 667  # naira untouched
    assert fx_rate.usd_total(10, custom.price_usd_per_credit) == 6
    assert fx_rate.usd_total(1, custom.price_usd_per_credit) == 1


def test_buying_custom_credits_in_dollars_charges_what_the_button_shows_with_premium(monkeypatch):
    monkeypatch.setattr(fx_rate, "fetch_live", Feed(1366.70))
    svc, out, sent, stored = _checkout(monkeypatch, 10, "USD")
    shown = fx_rate.usd_total(10, {t.tier_id: t for t in _run(svc.get_all_tiers())}["custom"].price_usd_per_credit)
    assert out.currency == sent["currency"] == stored["currency"] == "USD"
    assert out.amount == stored["amount"] == shown == 6 and sent["amount"] == 600  # cents
    assert stored["credit_quantity"] == 10


def test_buying_custom_credits_in_naira_is_unchanged(monkeypatch):
    monkeypatch.setattr(fx_rate, "fetch_live", Feed(1366.70))
    _, out, sent, stored = _checkout(monkeypatch, 10, "NGN")
    assert out.currency == sent["currency"] == "NGN"
    assert out.amount == stored["amount"] == 6670 and sent["amount"] == 667000  # kobo
