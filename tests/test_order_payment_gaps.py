"""Money and stock on an order stay right when things happen late, twice, halfway or in the wrong currency."""
import asyncio
import hashlib
import hmac
import json
from datetime import timedelta

import pytest

from app.agents.catalog import reservations
from app.agents.orders import service
from app.agents.orders.models import ORDERS, PAYMENTS
from tests.test_orders import _hook, customer_got, draft, env, item, stock_of  # noqa: F401
from tests.test_orders_scenarios import confirmed, get, pay, run

FULL = 4_500_000


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setenv("ORDERS_PAYMENT_WEBHOOK_SECRET", "s3cret")


def ask(env, oid):
    return env.post(f"/orders/{oid}/payment-requests", json={})


def paid(env, oid, txn, amount=FULL, **over):
    return _hook(env, {"type": "payment.succeeded", "business_id": "b1", "order_id": oid, "amount": amount, "transaction_id": txn,
                       "provider": "psp", **over})


def messages(env, oid, kind=None):
    rows = run(env.db.order_notifications.find({"order_id": oid}).to_list(50))
    return [r for r in rows if kind in (None, r["kind"])]


def past(hours=49):
    return service.utcnow() + timedelta(hours=hours)


# ── 1. an order with a payment link still runs out ───────────────────────────

def test_an_order_that_was_asked_to_pay_but_never_did_expires_and_frees_its_stock(env):
    shoe = item(env, initial_quantity=1)
    oid = confirmed(env, shoe)["id"]
    assert ask(env, oid).status_code == 201 and get(env, oid)["payment_status"] == "pending"
    assert run(service.expire_due(env.db, "b1", past())) == 1
    got = get(env, oid)
    assert got["status"] == "expired" and got["refund_due"] is False
    assert stock_of(env, shoe["id"])["available"] == 1
    assert len(messages(env, oid, "cancelled")) == 1, "the customer hears once"
    assert run(service.expire_due(env.db, "b1", past())) == 0


def test_asking_for_payment_at_the_last_minute_leaves_time_to_pay(env):
    oid = confirmed(env, item(env))["id"]
    run(env.db[ORDERS].update_one({"_id": oid}, {"$set": {"payment_due_at": service.utcnow() + timedelta(minutes=1)}}))
    ask(env, oid)
    assert run(service.expire_due(env.db, "b1", service.utcnow() + timedelta(minutes=10))) == 0
    assert run(service.expire_due(env.db, "b1", service.utcnow() + timedelta(minutes=31))) == 1


def test_orders_that_lapsed_long_ago_close_without_messaging_anyone(env):
    oid = confirmed(env, item(env))["id"]
    ask(env, oid)
    assert run(service.expire_due(env.db, "b1", past(48 + 25))) == 1
    assert get(env, oid)["status"] == "expired" and not messages(env, oid, "cancelled")


def test_a_payment_that_lands_as_the_order_expires_is_kept_and_the_order_goes_ahead(env):
    """Since 22 Dec: paid in full and still in stock, so the order is back on instead of owed back (see test_paid_late)."""
    shoe = item(env, initial_quantity=1)
    oid = confirmed(env, shoe)["id"]
    ref = ask(env, oid).json()["reference"]
    run(service.expire_due(env.db, "b1", past()))
    assert paid(env, oid, "t1", reference=ref).status_code == 200
    got = get(env, oid)
    assert got["status"] == "confirmed" and got["paid_amount"] == FULL and got["refund_due"] is False
    assert stock_of(env, shoe["id"])["on_hand"] == 0


# ── 2. nobody is asked to pay for something that is gone ─────────────────────

def lapse_hold(env, minutes=31):
    return run(reservations.expire_due(env.db, "b1", now=service.utcnow() + timedelta(minutes=minutes)))


def test_asking_for_payment_takes_a_lapsed_hold_again(env):
    shoe = item(env, initial_quantity=1)
    oid = confirmed(env, shoe)["id"]
    assert lapse_hold(env) == 1 and stock_of(env, shoe["id"])["available"] == 1
    assert ask(env, oid).status_code == 201
    assert stock_of(env, shoe["id"])["available"] == 0, "held again while they pay"
    paid(env, oid, "t1")
    row = stock_of(env, shoe["id"])
    assert get(env, oid)["payment_status"] == "paid" and row["on_hand"] == 0 and row["reserved"] == 0


def test_payment_is_not_requested_once_someone_else_has_the_last_one(env):
    shoe = item(env, initial_quantity=1)
    first = confirmed(env, shoe)["id"]
    lapse_hold(env)
    confirmed(env, shoe)
    res = ask(env, first)
    assert res.status_code == 409 and "no longer available" in res.json()["detail"]
    assert get(env, first)["payment_status"] == "unpaid" and not get(env, first)["payments"]


def test_a_hold_about_to_end_is_kept_long_enough_to_pay_and_a_longer_one_is_left_alone(env):
    shoe = item(env, initial_quantity=1, reservation_minutes=30)
    oid = confirmed(env, shoe)["id"]
    res_id = get(env, oid)["lines"][0]["reservation_id"]
    run(env.db.catalog_reservations.update_one({"_id": res_id}, {"$set": {"expires_at": service.utcnow() + timedelta(minutes=2)}}))
    ask(env, oid)
    assert lapse_hold(env, 20) == 0
    longer = item(env, name="Boot", sku="B-1", initial_quantity=1, reservation_minutes=600)
    oid2 = confirmed(env, longer)["id"]
    rid2 = get(env, oid2)["lines"][0]["reservation_id"]
    before = run(reservations.get_reservation(env.db, "b1", rid2))["expires_at"]
    ask(env, oid2)
    assert run(reservations.get_reservation(env.db, "b1", rid2))["expires_at"] == before, "the business's own setting stands"


# ── 3. a crash halfway through a payment is finished later ───────────────────

def crash_once(monkeypatch, name):
    real, state = getattr(service, name), {"left": 1}

    async def boom(*a, **k):
        if state["left"]:
            state["left"] -= 1
            raise RuntimeError("the app stopped here")
        return await real(*a, **k)
    monkeypatch.setattr(service, name, boom)


@pytest.mark.parametrize("where", ["_recompute_payment", "_commit_if_paid"])
def test_the_sweep_finishes_a_payment_the_app_never_got_to_apply(env, monkeypatch, where):
    shoe = item(env, initial_quantity=1)
    oid = confirmed(env, shoe)["id"]
    crash_once(monkeypatch, where)
    with pytest.raises(RuntimeError):
        paid(env, oid, "t1")
    assert run(service.settle_unfinished(env.db)) == 0, "someone may still be working on it"
    assert run(service.settle_unfinished(env.db, now=service.utcnow() + timedelta(minutes=2))) == 1
    got, row = get(env, oid), stock_of(env, shoe["id"])
    assert got["payment_status"] == "paid" and got["paid_amount"] == FULL and row["on_hand"] == 0 and row["reserved"] == 0
    assert run(service.settle_unfinished(env.db, now=service.utcnow() + timedelta(minutes=9))) == 0
    assert len(messages(env, oid, "payment_status_changed")) == 1


def test_the_providers_retry_finishes_it_too_and_never_counts_twice(env, monkeypatch):
    shoe = item(env, initial_quantity=1)
    oid = confirmed(env, shoe)["id"]
    crash_once(monkeypatch, "_recompute_payment")
    with pytest.raises(RuntimeError):
        paid(env, oid, "t1")
    run(env.db[PAYMENTS].update_one({"order_id": oid}, {"$set": {"settling_at": service.utcnow() - timedelta(minutes=2)}}))
    assert paid(env, oid, "t1").json()["payment_status"] == "paid"
    assert paid(env, oid, "t1").status_code == 200
    got = get(env, oid)
    assert got["paid_amount"] == FULL and len(got["payments"]) == 1


def test_an_order_with_saved_money_is_never_expired(env, monkeypatch):
    oid = confirmed(env, item(env))["id"]
    crash_once(monkeypatch, "_recompute_payment")
    with pytest.raises(RuntimeError):
        paid(env, oid, "t1")
    assert run(service.expire_due(env.db, "b1", past())) == 0
    assert get(env, oid)["status"] == "confirmed" and get(env, oid)["payment_status"] == "paid"


# ── 4. extra money is written down and owed back ─────────────────────────────

def refund(env, oid, amount):
    rid = env.post(f"/orders/{oid}/refund-requests", json={"amount": amount, "reason": "paid twice"}).json()["id"]
    return _hook(env, {"type": "refund.completed", "business_id": "b1", "order_id": oid, "refund_id": rid, "provider_reference": "r1"})


def test_paying_twice_keeps_both_payments_and_owes_the_second_back(env):
    shoe = item(env, initial_quantity=2)
    oid = confirmed(env, shoe)["id"]
    ref = ask(env, oid).json()["reference"]
    assert paid(env, oid, "t1", reference=ref).status_code == 200
    assert paid(env, oid, "t2", reference=ref).status_code == 200
    got = get(env, oid)
    assert got["paid_amount"] == 2 * FULL and got["overpaid_amount"] == FULL and got["refund_due"] is True
    assert got["payment_status"] == "paid" and got["due_amount"] == 0 and len(got["payments"]) == 2
    assert stock_of(env, shoe["id"])["on_hand"] == 1, "one sale, not two"
    assert len(messages(env, oid, "payment_overpaid")) == 1
    paid(env, oid, "t2", reference=ref)
    assert get(env, oid)["paid_amount"] == 2 * FULL
    refund(env, oid, FULL)
    done = get(env, oid)
    assert done["payment_status"] == "paid" and done["refund_due"] is False and done["overpaid_amount"] == 0


def test_a_single_payment_that_is_too_much_pays_the_order_and_owes_the_difference(env):
    oid = confirmed(env, item(env))["id"]
    paid(env, oid, "t1", amount=FULL + 500_000)
    got = get(env, oid)
    assert got["payment_status"] == "paid" and got["overpaid_amount"] == 500_000 and got["due_amount"] == 0
    env.post(f"/orders/{oid}/adjustments", json={"kind": "fee", "amount": 500_000, "reason": "gift wrap"})
    got = get(env, oid)
    assert got["overpaid_amount"] == 0 and got["refund_due"] is False and got["due_amount"] == 0 and got["payment_status"] == "paid"


def test_money_for_a_finished_order_is_not_lost(env):
    oid = confirmed(env, item(env))["id"]
    paid(env, oid, "t1")
    env.post(f"/orders/{oid}/fulfilments", json={"line_id": get(env, oid)["lines"][0]["id"], "status": "fulfilled"})
    customer_got(env, oid)
    assert get(env, oid)["status"] == "completed"
    assert paid(env, oid, "t2").status_code == 200
    got = get(env, oid)
    assert got["status"] == "completed" and got["overpaid_amount"] == FULL and got["refund_due"] is True


def test_a_card_that_fails_then_works_on_the_same_reference_is_counted(env):
    oid = confirmed(env, item(env))["id"]
    ref = ask(env, oid).json()["reference"]
    _hook(env, {"type": "payment.failed", "business_id": "b1", "order_id": oid, "reference": ref})
    assert get(env, oid)["payment_status"] == "unpaid"
    paid(env, oid, "t1", reference=ref)
    got = get(env, oid)
    assert got["payment_status"] == "paid" and len(got["payments"]) == 1


def test_too_much_typed_in_by_the_team_is_still_refused_as_a_typo(env):
    oid = confirmed(env, item(env))["id"]
    assert pay(env, oid, FULL + 1).status_code == 409 and get(env, oid)["paid_amount"] == 0


def test_a_provider_payment_must_be_traceable_and_a_bare_reference_counts_once(env):
    oid = confirmed(env, item(env))["id"]
    ref = ask(env, oid).json()["reference"]
    assert paid(env, oid, "").status_code == 400
    assert paid(env, oid, "", reference=ref).status_code == 200 and paid(env, oid, "", reference=ref).status_code == 200
    assert get(env, oid)["paid_amount"] == FULL


# ── 5. the currency has to match ─────────────────────────────────────────────

def test_the_wrong_currency_never_pays_an_order_but_is_kept_and_flagged(env):
    shoe = item(env, initial_quantity=1)
    oid = confirmed(env, shoe)["id"]
    assert paid(env, oid, "t1", currency="USD").status_code == 200
    got = get(env, oid)
    assert got["paid_amount"] == 0 and got["payment_status"] != "paid"
    assert [f["reason"] for f in got["exception_flags"]] == ["currency_mismatch"]
    assert [(p["status"], p["currency"]) for p in got["payments"]] == [("review", "USD")]
    paid(env, oid, "t1", currency="USD")
    assert len(get(env, oid)["payments"]) == 1
    paid(env, oid, "t2", currency="ngn")
    got = get(env, oid)
    assert got["payment_status"] == "paid" and [f["reason"] for f in got["exception_flags"]] == ["currency_mismatch"], "still needs a look"


def test_an_event_with_no_currency_is_refused_so_the_sender_fixes_it(env):
    oid = confirmed(env, item(env))["id"]
    raw = json.dumps({"type": "payment.succeeded", "business_id": "b1", "order_id": oid, "amount": FULL, "transaction_id": "t1"}).encode()
    sig = "sha256=" + hmac.new(b"s3cret", raw, hashlib.sha256).hexdigest()
    res = env.post("/orders/webhooks/payments", content=raw, headers={"x-uri-signature": sig, "content-type": "application/json"})
    assert res.status_code == 400 and get(env, oid)["paid_amount"] == 0


def test_two_payments_at_the_same_moment_are_both_kept(env):
    oid = confirmed(env, item(env))["id"]
    ref = ask(env, oid).json()["reference"]

    async def both():
        await asyncio.gather(*(service.record_payment(env.db, "b1", oid, FULL, "provider", "provider:psp", reference=ref, transaction_id=t,
                                                      currency="NGN") for t in ("a", "b", "a")))
    run(both())
    got = get(env, oid)
    assert got["paid_amount"] == 2 * FULL and len(got["payments"]) == 2 and got["refund_due"] is True


def test_cancelling_an_overpaid_order_owes_everything_back_not_only_the_extra(env):
    oid = confirmed(env, item(env))["id"]
    paid(env, oid, "t1", amount=FULL + 500_000)
    out = env.post(f"/orders/{oid}/cancel", json={"reason": "changed mind"}).json()
    assert out["status"] == "cancelled" and out["refund_due"] is True and out["overpaid_amount"] == 0
    assert out["paid_amount"] == FULL + 500_000
