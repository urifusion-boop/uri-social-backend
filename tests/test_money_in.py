"""Money in: one month of what customers paid, what came off, and what the shop keeps."""
from datetime import timedelta

from app.agents.catalog.models import utcnow
from app.agents.checkout import money_in
from app.agents.checkout.payments import squad
from app.agents.orders.models import ORDERS, PAYMENTS, REFUNDS
from tests.test_checkout import bank, details, orders_env, place, start  # noqa: F401
from tests.test_checkout import env as checkout_env  # noqa: F401
from tests.test_checkout_payments import env as paid_env  # noqa: F401
from tests.test_checkout_payments import pay, placed, ref_of
from tests.test_orders_scenarios import get, run
from tests.test_uri_fees import env, sold  # noqa: F401


def month(env, which=""):
    res = env.get("/checkout-settings/money-in" + (f"?month={which}" if which else ""))
    assert res.status_code == 200, res.text
    return res.json()


def test_squads_fee_is_read_from_what_reached_the_shop():
    assert squad.kept({"merchant_amount": 9157500, "fee": 925}, 9250000) == 92500        # what the sandbox answered
    assert squad.kept({"fee": "925"}, 9250000) == 92500
    assert squad.kept({}, 9250000) is None and squad.kept({"merchant_amount": "x", "fee": None}, 100) is None
    assert squad.kept({"merchant_amount": 9999999999}, 100) is None and squad.kept({"fee": 5}, 100) is None


def test_a_card_payment_shows_squads_fee_and_uris_and_what_the_shop_keeps(env):
    _, oid, url, _ = placed(env)
    ref = ref_of(env, pay(env, url, "card").json())
    env.squad.pages[ref].update(transaction_status="Success", merchant_amount=4_500_000 - 54_000)
    env.post("/checkout/webhooks/squad", json={"TransactionRef": ref})
    assert get(env, oid)["payment_status"] == "paid"
    got = month(env)
    row = got["rows"][0]
    assert row["paid"] == 4_500_000 and row["payment_fee"] == 54_000 and row["uri_fee"] == 90_000
    assert row["you_get"] == 4_500_000 - 54_000 - 90_000 and row["how"] == ["Squad, card"] and not row["fee_unknown"]
    assert got["total"] == {"paid": 4_500_000, "refunded": 0, "payment_fees": 54_000, "uri_fees": 90_000, "delivery": 0, "you_get": 4_356_000}
    assert got["fees_owed"] == 90_000 and got["currency"] == "NGN"


def test_delivery_routed_to_uri_is_not_counted_as_the_shops_money(env):
    # When the split sends the delivery fee to Uri (Uri books and pays the rider), the shop's "you get"
    # excludes it, and it shows on its own line.
    from app.agents.orders.models import PAYMENTS
    _, oid, url, _ = placed(env)
    ref = ref_of(env, pay(env, url, "card").json())
    env.squad.pages[ref].update(transaction_status="Success", merchant_amount=4_500_000 - 54_000)
    env.post("/checkout/webhooks/squad", json={"TransactionRef": ref})
    # the split sent Uri the 2% commission (fee_taken) and the delivery fee (delivery_taken)
    run(env.db[PAYMENTS].update_one({"order_id": oid, "status": "paid"},
                                    {"$set": {"online.delivery_taken": 150_000}}))
    got = month(env)
    row = got["rows"][0]
    assert row["delivery"] == 150_000
    assert row["you_get"] == 4_500_000 - 54_000 - 90_000 - 150_000
    assert got["total"]["delivery"] == 150_000
    assert got["total"]["you_get"] == 4_500_000 - 54_000 - 90_000 - 150_000


def test_squad_not_saying_its_fee_is_shown_as_unknown_not_zero(env):
    _, oid, url, _ = placed(env)
    ref = ref_of(env, pay(env, url, "card").json())
    env.squad.pages[ref]["transaction_status"] = "Success"
    env.post("/checkout/webhooks/squad", json={"TransactionRef": ref})
    got = month(env)
    assert got["rows"][0]["fee_unknown"] and got["fee_unknown"] and got["rows"][0]["payment_fee"] == 0


def test_money_the_shop_recorded_has_no_payment_fee_and_refunds_come_off(env):
    oid, _ = sold(env)
    pay_ = run(env.db[PAYMENTS].find_one({"order_id": oid, "status": "paid"}))
    run(env.db[PAYMENTS].update_one({"_id": pay_["_id"]}, {"$set": {"method": "cash"}}))
    r = env.post(f"/orders/{oid}/refund-requests", json={"amount": 500_000, "reason": "x"}).json()
    assert month(env)["rows"][0]["refunded"] == 0, "asking for a refund isn't sending it"
    env.post(f"/orders/{oid}/refunds/{r['id']}/complete", json={})
    row = month(env)["rows"][0]
    assert row["how"] == ["Cash"] and row["payment_fee"] == 0 and not row["fee_unknown"]
    assert row["refunded"] == 500_000 and row["uri_fee"] == 80_000 and row["you_get"] == 4_500_000 - 500_000 - 80_000


def test_each_month_only_holds_its_own_money_and_uris_fee_is_charged_once(env):
    oid, _ = sold(env, pay=False)
    env.post(f"/orders/{oid}/payments", json={"amount": 2_000_000})
    env.post(f"/orders/{oid}/payments", json={"amount": 2_500_000})
    first, second = run(env.db[PAYMENTS].find({"order_id": oid, "status": "paid"}).sort("confirmed_at", 1).to_list(5))
    last_month = utcnow().replace(day=1) - timedelta(days=3)
    run(env.db[PAYMENTS].update_one({"_id": first["_id"]}, {"$set": {"confirmed_at": last_month}}))
    now, before = month(env), month(env, f"{last_month.year:04d}-{last_month.month:02d}")
    assert now["rows"][0]["paid"] == 2_500_000 and now["rows"][0]["uri_fee"] == 0
    assert before["rows"][0]["paid"] == 2_000_000 and before["rows"][0]["uri_fee"] == 90_000
    assert now["months"][:2] == [now["month"], before["month"]]
    assert month(env, "2021-01")["rows"] == []


def test_lagos_midnight_decides_the_month(env):
    oid, _ = sold(env)
    pay_ = run(env.db[PAYMENTS].find_one({"order_id": oid, "status": "paid"}))
    # 23:30 UTC on 31 Dec is already 1 January in Lagos
    run(env.db[PAYMENTS].update_one({"_id": pay_["_id"]}, {"$set": {"confirmed_at": utcnow().replace(year=2025, month=12, day=31, hour=23, minute=30)}}))
    assert month(env, "2025-12")["rows"] == [] and month(env, "2026-01")["rows"][0]["paid"] == 4_500_000


def test_test_orders_are_left_out(env):
    oid, _ = sold(env)
    run(env.db[ORDERS].update_one({"_id": oid}, {"$set": {"test": True}}))
    assert month(env)["rows"] == [] and month(env)["total"]["paid"] == 0


def test_a_bad_month_is_refused_and_staff_cannot_look(env, monkeypatch):
    assert env.get("/checkout-settings/money-in?month=2026-13").status_code == 422
    assert env.get("/checkout-settings/money-in?month=dec").status_code == 422
    from app.services.AgencyService import AgencyService

    async def no(*a):
        return False
    monkeypatch.setattr(AgencyService, "is_agency_admin", no)
    env.who["agency_id"] = "a1"
    assert env.get("/checkout-settings/money-in").status_code == 403


def test_bounds_follow_lagos_time():
    which, start, end = money_in._bounds("2026-12", utcnow())
    assert which == "2026-12" and start.isoformat() == "2026-11-30T23:00:00" and end.isoformat() == "2026-12-31T23:00:00"
    assert REFUNDS == "order_refunds"
