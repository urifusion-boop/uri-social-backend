"""Who can do what: refund limits for each role, asking for approval above them, and who changes where money goes."""
import pytest
from mongomock_motor import AsyncMongoMockClient

from app.agents.inbox import business
from app.agents.orders import permissions
from app.services.AgencyService import AgencyService
from tests.test_checkout import bank, details, orders_env, place, start  # noqa: F401
from tests.test_checkout import env as checkout_env  # noqa: F401
from tests.test_checkout_payments import PAYOUT, online
from tests.test_checkout_payments import env as paid_env  # noqa: F401
from tests.test_orders_scenarios import get, run
from tests.test_uri_fees import env, sold  # noqa: F401


def be(env, monkeypatch, role, user="u2"):
    """owner, manager or staff, the way the routes work it out."""
    if role == "owner":
        env.who.pop("agency_id", None)
        env.who["user_id"] = "u1"
        return

    async def admin(*a):
        return role == "manager"
    monkeypatch.setattr(AgencyService, "is_agency_admin", admin)
    env.who.update(agency_id="a1", user_id=user)


def ask(env, oid, kobo):
    return env.post(f"/orders/{oid}/refund-requests", json={"amount": kobo, "reason": "x"})


@pytest.fixture()
def told(monkeypatch):
    sent = []

    async def tell(db, business_id, title, text):
        sent.append(title)
    monkeypatch.setattr(permissions, "tell_owner", tell)
    return sent


def test_the_defaults_are_the_designs(env):
    got = env.get("/checkout-settings/team-rules").json()
    assert got["manager_refund"] == {"mode": "upto", "limit": 5_000_000} and got["staff_refund"] == {"mode": "ask", "limit": 0}
    assert got["manager_payments"] is False and got["role"] == "owner" and got["can_edit"]


def test_a_manager_refunds_up_to_the_limit_and_asks_above_it(env, monkeypatch, told):
    oid, _ = sold(env)                                       # ₦45,000 paid
    be(env, monkeypatch, "manager")
    first = ask(env, oid, 3_000_000).json()
    assert first["status"] == "requested" and not told
    second = ask(env, oid, 1_000_000).json()                 # still ₦40,000 in all
    assert second["status"] == "requested"
    third = ask(env, oid, 500_000).json()                    # ₦45,000 in all, still under ₦50,000
    assert third["status"] == "requested"
    env.post(f"/orders/{oid}/refunds/{first['id']}/complete", json={})
    other, _ = sold(env, price=80000)
    be(env, monkeypatch, "manager")
    big = ask(env, other, 6_000_000).json()
    assert big["status"] == "asking" and told == [f"Refund to approve on {get(env, other)['order_number']}"]
    assert env.post(f"/orders/{other}/refunds/{big['id']}/complete", json={}).status_code in (200, 409)
    assert get(env, other)["refunded_amount"] == 0, "an unapproved refund is never paid out"


def test_support_must_ask_and_the_owner_approves_or_declines(env, monkeypatch, told):
    oid, _ = sold(env)
    be(env, monkeypatch, "staff")
    a = ask(env, oid, 1_000_000)
    assert a.status_code == 201 and a.json()["status"] == "asking"
    b = ask(env, oid, 500_000).json()
    assert env.post(f"/orders/{oid}/refunds/{a.json()['id']}/approve", json={}).status_code == 403
    be(env, monkeypatch, "owner")
    assert env.post(f"/orders/{oid}/refunds/{a.json()['id']}/approve", json={}).json()["status"] == "requested"
    assert env.post(f"/orders/{oid}/refunds/{a.json()['id']}/approve", json={}).status_code == 409, "answered once"
    got = env.post(f"/orders/{oid}/refunds/{b['id']}/decline", json={"note": "Item was used"}).json()
    assert got["status"] == "declined" and got["decision_note"] == "Item was used"
    env.post(f"/orders/{oid}/refunds/{a.json()['id']}/complete", json={})
    assert get(env, oid)["refunded_amount"] == 1_000_000
    assert env.post(f"/orders/{oid}/refunds/{a.json()['id']}/whatever", json={}).status_code == 404


def test_a_manager_can_approve_within_their_limit_but_not_their_own_or_above(env, monkeypatch, told):
    oid, _ = sold(env)
    be(env, monkeypatch, "staff", "u3")
    small = ask(env, oid, 1_000_000).json()
    be(env, monkeypatch, "manager", "u2")
    assert env.post(f"/orders/{oid}/refunds/{small['id']}/approve", json={}).json()["status"] == "requested"
    other, _ = sold(env, price=90000)
    be(env, monkeypatch, "manager", "u2")
    mine = ask(env, other, 6_000_000).json()
    assert mine["status"] == "asking"
    assert env.post(f"/orders/{other}/refunds/{mine['id']}/approve", json={}).status_code == 403
    be(env, monkeypatch, "staff", "u3")
    big = ask(env, other, 2_000_000).json()
    be(env, monkeypatch, "manager", "u2")
    assert env.post(f"/orders/{other}/refunds/{big['id']}/approve", json={}).status_code == 403, "₦80,000 asked in all"


def test_nobody_can_ask_for_more_than_was_paid(env, monkeypatch, told):
    oid, _ = sold(env)
    be(env, monkeypatch, "staff")
    ask(env, oid, 4_000_000)
    assert ask(env, oid, 600_000).status_code == 409


def test_only_the_owner_changes_the_rules_and_they_are_checked(env, monkeypatch):
    bad = [{"manager_refund": {"mode": "upto", "limit": 0}}, {"manager_refund": {"mode": "upto"}}, {"staff_refund": {"mode": "any"}},
           {"manager_refund": "any"}, {"manager_payments": "yes"}, {"manager_refund": {"mode": "upto", "limit": 2_000_000_000}}]
    for body in bad:
        assert env.put("/checkout-settings/team-rules", json=body).status_code == 422, body
    got = env.put("/checkout-settings/team-rules", json={"manager_refund": {"mode": "any"}, "staff_refund": {"mode": "upto", "limit": 1_000_000},
                                                         "manager_payments": True}).json()
    assert got["manager_refund"] == {"mode": "any", "limit": 0} and got["staff_refund"]["limit"] == 1_000_000 and got["manager_payments"]
    be(env, monkeypatch, "manager")
    assert env.put("/checkout-settings/team-rules", json={"manager_payments": False}).status_code == 403
    seen = env.get("/checkout-settings/team-rules").json()
    assert seen["role"] == "manager" and not seen["can_edit"]
    oid, _ = sold(env)
    be(env, monkeypatch, "staff")
    assert ask(env, oid, 1_000_000).json()["status"] == "requested", "support may now refund up to ₦10,000"


def test_where_money_goes_is_the_owners_unless_they_let_managers(env, monkeypatch):
    be(env, monkeypatch, "manager")
    assert env.put("/checkout-settings/payouts", json=PAYOUT).status_code == 403
    assert not env.get("/checkout-settings/payouts").json()["can_edit"]
    be(env, monkeypatch, "owner")
    env.put("/checkout-settings/team-rules", json={"manager_payments": True})
    be(env, monkeypatch, "manager")
    online(env)
    be(env, monkeypatch, "staff")
    assert env.put("/checkout-settings/payouts", json=PAYOUT).status_code == 403


def test_bank_details_for_customers_only_change_for_those_allowed():
    db = AsyncMongoMockClient()["who"]
    pay = {"payments": {"methods": [{"type": "bank", "bank_name": "GTBank", "account_name": "Naya Hair", "account_number": "0123456789"}]}}
    run(business.save(db, "b1", pay))
    run(business.save(db, "b1", {**pay, "returns": {"policy": "7 days"}}, payments_ok=False))     # sent back unchanged: fine
    other = {"payments": {"methods": [{"type": "bank", "bank_name": "Opay", "account_name": "Someone", "account_number": "9999999999"}]}}
    with pytest.raises(business.NotAllowed):
        run(business.save(db, "b1", other, payments_ok=False))
    assert run(business.load(db, "b1"))["payments"]["methods"][0]["account_number"] == "0123456789"
    assert run(business.load(db, "b1"))["returns"]["policy"] == "7 days"
