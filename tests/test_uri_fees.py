"""Uri's 2%: one ledger line per sale, a balance that always adds up, and the shop's bank details paused while it's owed."""
import asyncio
from datetime import datetime, timedelta

import pytest

from app.agents.catalog.models import utcnow
from app.agents.checkout import fees
from app.agents.inbox import business
from app.agents.orders.models import ORDERS, PAYMENTS
from tests.test_checkout import bank, details, orders_env, place, start  # noqa: F401
from tests.test_checkout import env as checkout_env  # noqa: F401
from tests.test_checkout_payments import env as paid_env  # noqa: F401
from tests.test_orders import item
from tests.test_orders_scenarios import get, run


@pytest.fixture()
def env(paid_env, monkeypatch):
    monkeypatch.setattr(fees, "LOOK_AGAIN", timedelta(0))
    bank(paid_env)
    return paid_env


def sold(env, price=45000, pay=True, **over):
    shoe = item(env, sku=f"F{utcnow().timestamp()}", price=price, initial_quantity=5)
    _, order, url = start(env, shoe=shoe, **over)
    details(env, url)
    total = place(env, url).json()["total"]
    if pay:
        assert env.post(f"/orders/{order['id']}/payments", json={"amount": total}).status_code == 200
    return order["id"], url


def owes(env):
    res = env.get("/checkout-settings/fees")
    assert res.status_code == 200, res.text
    return res.json()


def age(env, days):
    old = utcnow() - timedelta(days=days)
    run(env.db[fees.LEDGER].update_many({}, {"$set": {"at": old}}))
    run(fees._recount(env.db, "b1"))


def squad_says(env, state="Success"):
    ref = next(r for r in reversed(list(env.squad.pages)) if r.startswith("URIFEE"))
    env.squad.pages[ref]["transaction_status"] = state
    return ref


# ── what is owed ─────────────────────────────────────────────────────────────

def test_a_directly_paid_sale_adds_two_percent_once(env):
    oid, _ = sold(env)
    got = owes(env)
    assert got["balance"] == 90_000 and got["lines"][0]["sale"] == 4_500_000 and not got["paused"]
    for _ in range(3):
        run(fees.sync(env.db, "b1", oid))
    assert owes(env)["balance"] == 90_000 and len(owes(env)["lines"]) == 1
    sold(env, price=500_000)
    assert owes(env)["balance"] == 290_000, "never more than N2,000 on one sale"
    assert env.get(f"/orders/{oid}").json()["uri_fee"] == 90_000


def test_part_payments_refunds_and_cancelling_correct_the_line(env):
    oid, _ = sold(env, pay=False)
    assert owes(env)["balance"] == 0
    env.post(f"/orders/{oid}/payments", json={"amount": 2_250_000})
    assert owes(env)["balance"] == 45_000
    env.post(f"/orders/{oid}/payments", json={"amount": 2_250_000})
    r = env.post(f"/orders/{oid}/refund-requests", json={"amount": 2_250_000, "reason": "x"}).json()
    assert owes(env)["balance"] == 90_000, "asking for a refund isn't sending it"
    env.post(f"/orders/{oid}/refunds/{r['id']}/complete", json={})
    assert owes(env)["balance"] == 45_000
    other, _ = sold(env)
    env.post(f"/orders/{other}/cancel", json={"reason": "x"})
    assert owes(env)["balance"] == 45_000


def test_what_a_payment_company_already_kept_is_not_owed_again(env):
    oid, _ = sold(env)
    pay = run(env.db[PAYMENTS].find_one({"order_id": oid, "status": "paid"}))
    run(env.db[PAYMENTS].update_one({"_id": pay["_id"]}, {"$set": {"online.fee_taken": 90_000}}))
    run(fees.sync(env.db, "b1", oid))
    got = owes(env)
    assert got["balance"] == 0 and got["lines"][0]["taken"] == 90_000
    run(env.db[ORDERS].update_one({"_id": oid}, {"$set": {"refunded_amount": 4_500_000}}))
    run(fees.sync(env.db, "b1", oid))
    assert owes(env)["balance"] == -90_000, "a refund gives it back as credit"


def test_records_other_currencies_and_older_sales_are_free(env, monkeypatch):
    shoe = item(env, sku="REC", initial_quantity=5)
    typed = env.post("/orders", json={"items": [{"catalog_item_id": shoe["id"], "quantity": 1}], "source": "dashboard"}).json()
    env.post(f"/orders/{typed['id']}/confirm", json={"customer_accepted": True})
    env.post(f"/orders/{typed['id']}/payments", json={"amount": typed["total"]})
    assert owes(env)["balance"] == 0
    monkeypatch.setattr(fees.settings, "URI_FEES_FROM", "2099-01-01")
    sold(env)
    assert owes(env)["balance"] == 0
    monkeypatch.setattr(fees.settings, "URI_FEES_FROM", "")
    for name, day in (("production", datetime(2026, 12, 28)), ("", datetime(2026, 12, 28)), ("development", datetime(2026, 12, 21))):
        monkeypatch.setenv("APP_ENV", name)
        assert fees.since() == day
    monkeypatch.setenv("APP_ENV", "production")
    assert owes(env) == {"available": False} and env.post("/checkout-settings/fees/pay").status_code == 404
    monkeypatch.setattr(fees.settings, "URI_FEES_FROM", "soon")
    assert fees.since() is None


def test_a_missed_sale_is_caught_by_the_outbox(env, monkeypatch):
    real, tries = fees._recount, []

    async def broken(db, biz):
        tries.append(1)
        raise RuntimeError("down")
    monkeypatch.setattr(fees, "_recount", broken)
    oid, _ = sold(env)
    assert tries and get(env, oid)["payment_status"] == "paid", "the sale itself is never held up"
    monkeypatch.setattr(fees, "_recount", real)
    monkeypatch.setattr("app.database.get_db", lambda: env.db)
    monkeypatch.setattr("app.core.primary_db.primary", lambda db: db)
    run(fees.heard_event({"type": "order.payment_status_changed", "business_id": "b1", "payload": {"order_id": oid}}))
    run(fees.heard_event({"type": "stock.changed", "business_id": "b1", "payload": {}}))
    assert owes(env)["balance"] == 90_000


def test_many_changes_at_once_still_add_up(env):
    ids = [sold(env)[0] for _ in range(4)]

    async def all_at_once():
        await asyncio.gather(*(fees.sync(env.db, "b1", i) for i in ids * 2), return_exceptions=True)
    run(all_at_once())
    assert owes(env)["balance"] == 360_000


def test_the_statement_comes_in_pages(env, monkeypatch):
    monkeypatch.setattr(fees, "PAGE", 2)
    for n in range(3):
        sold(env)
    age(env, 1)                                   # all at the very same moment
    first = owes(env)
    second = env.get("/checkout-settings/fees", params={"before": first["next"]}).json()
    seen = [x["id"] for x in first["lines"] + second["lines"]]
    assert len(seen) == len(set(seen)) == 3 and second["next"] is None


# ── the limit ────────────────────────────────────────────────────────────────

def shown(env, url):
    facts = " ".join(s["text"] for s in business.sources(run(business.for_customers(env.db, "b1"))))
    return bool((env.get(url).json()["pay"] or {}).get("methods")), "0123456789" in facts


def test_bank_details_pause_at_the_limit_and_come_back_when_paid(env):
    env.put("/checkout-settings/payouts", json={"on": True, "bank_code": "058", "account_number": "0123456789", "account_name": "Naya"})
    _, url = sold(env, pay=False)
    for _ in range(4):
        sold(env, price=500_000)
    assert shown(env, url) == (True, True) and not owes(env)["paused"]
    sold(env, price=500_000)
    got = owes(env)
    assert got["balance"] == 1_000_000 and got["paused"] and got["can_pay"]
    assert shown(env, url) == (False, False), "neither the page nor Jane gives them out"
    assert env.get(url).json()["pay"]["online"], "paying online still works"
    assert run(business.load(env.db, "b1"))["payments"]["methods"], "and the shop's own settings keep them"
    link = env.post("/checkout-settings/fees/pay").json()["url"]
    assert env.post("/checkout-settings/fees/pay").json()["url"] == link, "one page for one balance"
    path, body = env.squad.calls[-1] if env.squad.calls[-1][0] == "/transaction/initiate" else next(c for c in reversed(env.squad.calls) if c[0] == "/transaction/initiate")
    assert body["amount"] == 1_000_000 and body["payment_channels"] == ["card", "transfer", "ussd"] and "sub_merchant_id" not in body
    assert owes(env)["paused"], "opening the page isn't paying"
    squad_says(env)
    got = owes(env)
    assert got["balance"] == 0 and not got["paused"] and got["lines"][0]["kind"] == "payment" and shown(env, url) == (True, True)
    assert owes(env)["balance"] == 0, "counted once"


def test_an_old_fee_pauses_too_but_not_pennies(env):
    sold(env)
    age(env, 29)
    assert not owes(env)["paused"]
    age(env, 31)
    assert owes(env)["paused"]
    run(env.db[fees.LEDGER].update_many({}, {"$set": {"amount": 9_000}}))
    age(env, 60)
    got = owes(env)
    assert not got["paused"] and not got["can_pay"] and env.post("/checkout-settings/fees/pay").status_code == 409


def test_payments_clear_the_oldest_sales_first(env):
    sold(env)
    age(env, 31)
    sold(env)
    run(env.db[fees.LEDGER].insert_one({"_id": "payment:x", "business_id": "b1", "kind": "payment", "amount": -90_000, "at": utcnow()}))
    run(fees._recount(env.db, "b1"))
    got = owes(env)
    assert got["balance"] == 90_000 and not got["paused"], "what's left is from today"


def test_one_switch_removes_direct_transfer_for_everyone(env, monkeypatch):
    _, url = sold(env, pay=False)
    assert shown(env, url) == (True, True)
    monkeypatch.setattr(fees.settings, "CHECKOUT_DIRECT_TRANSFER", False)
    assert shown(env, url) == (False, False)
    sold(env)
    assert owes(env)["balance"] == 90_000 and owes(env)["direct"] is False


# ── paying ───────────────────────────────────────────────────────────────────

def test_a_failed_or_forgotten_payment_changes_nothing(env):
    sold(env)
    env.post("/checkout-settings/fees/pay")
    squad_says(env, "Failed")
    assert owes(env)["balance"] == 90_000
    env.post("/checkout-settings/fees/pay")
    ref = squad_says(env, "Pending")
    assert env.post("/checkout/webhooks/squad", json={"Event": "charge_successful", "TransactionRef": ref}).status_code == 200
    assert owes(env)["balance"] == 90_000, "a webhook's word is never enough"
    squad_says(env)
    run(env.db[fees.PAYINS].update_many({}, {"$set": {"online.next_check_at": utcnow() - timedelta(minutes=1)}}))
    run(fees.sweep(env.db))
    assert run(env.db[fees.ACCOUNTS].find_one({"_id": "b1"}))["balance"] == 0


def test_squad_being_down_is_said_plainly(env):
    sold(env)
    env.squad.up = False
    assert env.post("/checkout-settings/fees/pay").status_code == 502
    env.squad.up = True
    assert env.post("/checkout-settings/fees/pay").status_code == 200


def test_the_owner_is_told_once_each_time_it_pauses(env, monkeypatch):
    told = []

    async def tell(db, biz, balance):
        told.append(balance)
    monkeypatch.setattr(fees, "_tell_owner", tell)
    sold(env)
    run(fees.sweep(env.db))
    assert told == []
    age(env, 31)
    for _ in range(2):
        run(fees.sweep(env.db))
    assert told == [90_000]
    age(env, 1)
    run(fees.sweep(env.db))
    age(env, 31)
    run(fees.sweep(env.db))
    assert told == [90_000, 90_000]
