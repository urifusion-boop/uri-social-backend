"""Paying online through Squad: only Squad's own answer marks an order paid, and only in test mode."""
import json
from datetime import timedelta

import httpx
import pytest

from app.agents.catalog.models import utcnow
from app.agents.checkout import fees, links
from app.agents.checkout.payments import accounts, fee, flow, squad
from app.agents.checkout.router import settings_router
from app.agents.inbox import business, order_flow
from app.agents.orders import service
from app.agents.orders.models import PAYMENTS
from tests.test_checkout import bank, details, env as checkout_env, orders_env, place, start  # noqa: F401
from tests.test_orders import stock_of
from tests.test_orders_scenarios import get, run

PAYOUT = {"on": True, "bank_code": "058", "account_number": "0123456789", "account_name": "Naya Hair Ltd"}


class Bank:
    """Squad's sandbox, as its documentation describes it."""

    def __init__(self):
        self.calls, self.pages, self.accounts, self.pool = [], {}, {}, 1
        self.page_numbers = {}                                            # what Squad's own page shows: number -> reference
        self.dva = self.linking = self.up = True

    def __call__(self, req: httpx.Request) -> httpx.Response:
        body, path = json.loads(req.content or b"{}"), req.url.path
        self.calls.append((path, body))
        assert req.url.host == "sandbox-api-d.squadco.com" and req.headers["authorization"] == "Bearer sandbox_sk_x"
        ok = lambda data: httpx.Response(200, json={"status": 200, "success": True, "message": "Success", "data": data})
        no = lambda code, why: httpx.Response(code, json={"status": code, "success": False, "message": why, "data": {}})
        if not self.up:
            raise httpx.ConnectTimeout("down")
        if path == "/merchant/create-sub-users":
            return ok({"account_id": "AGG1"}) if self.linking else no(403, "Merchant authentication failed")
        if path == "/transaction/initiate":
            self.pages[body["transaction_ref"]] = {"transaction_status": "Pending", "transaction_amount": body["amount"]}
            return ok({"checkout_url": f"https://sandbox-pay.squadco.com/{body['transaction_ref']}"})
        if path.startswith("/transaction/verify/"):
            ref = path.rsplit("/", 1)[1]
            return ok({"transaction_ref": ref, "transaction_currency_id": "NGN", **self.pages[ref]}) if ref in self.pages else no(400, "Invalid")
        if path == "/virtual-account/create-dynamic-virtual-account":
            self.pool += 1
            return ok({}) if self.dva else no(404, "Merchant is not profiled for this service")
        if path == "/virtual-account/initiate-dynamic-virtual-account":
            if not self.dva or not self.pool:
                return no(400, "No account available")
            self.pool -= 1
            self.accounts[body["transaction_ref"]] = []
            return ok({"account_name": "SQUAD CHECKOUT", "account_number": f"48792{len(self.accounts):05d}", "bank": "GTBank",
                       "expected_amount": f"{body['amount'] / 100:.2f}", "transaction_reference": body["transaction_ref"]})
        if path.startswith("/virtual-account/get-dynamic-virtual-account-transactions/"):
            ref = path.rsplit("/", 1)[1]
            return ok({"count": 1, "rows": [{"transaction_status": s, "transaction_reference": ref} for s in self.accounts[ref]]})
        if path == "/virtual-account/simulate/payment" and "dva" not in body:   # a number from Squad's own page
            ref = self.page_numbers.get(body["virtual_account_number"])
            if not ref or body["amount"] != "45000":
                return no(404, "Virtual account not found")
            self.pages[ref] |= {"transaction_status": "Success", "transaction_type": "transfer"}
            return ok("Payment successful")
        if path == "/virtual-account/simulate/payment":
            assert body == {"virtual_account_number": body["virtual_account_number"], "amount": "45000", "dva": True}
            list(self.accounts.values())[-1].append("SUCCESS")
            return ok({})
        raise AssertionError(path)


@pytest.fixture()
def env(checkout_env, monkeypatch):
    e = checkout_env
    e.app.include_router(settings_router)
    e.squad = Bank()

    async def current():
        return squad.Squad("sandbox_sk_x", httpx.MockTransport(e.squad))
    monkeypatch.setattr(squad, "current", current)
    monkeypatch.setattr(fees.settings, "URI_FEES_FROM", "2020-01-01")
    monkeypatch.setattr(flow, "LOOK_AGAIN", timedelta(0))
    return e


def online(env, **over):
    res = env.put("/checkout-settings/payouts", json={**PAYOUT, **over})
    assert res.status_code == 200, res.text
    return res.json()


def placed(env, **over):
    online(env)
    shoe, order, url = start(env, **over)
    details(env, url)
    body = place(env, url).json()
    return shoe, order["id"], url, body


def pay(env, url, method):
    return env.post(f"{url}/pay", json={"method": method})


def ref_of(env, url_or_body):
    return url_or_body["pay_url"].rsplit("/", 1)[1]


# ── setting it up ────────────────────────────────────────────────────────────

def test_a_business_sets_its_own_account_once_and_can_switch_it_off(env):
    assert env.get("/checkout-settings/payouts").json()["on"] is False
    got = online(env)
    assert got["on"] and got["linked"] and got["test"] and (got["fee_percent"], got["fee_most"]) == (2, 200_000)
    assert env.squad.calls == [("/merchant/create-sub-users", {"display_name": "The shop", "account_name": "Naya Hair Ltd",
                                                              "account_number": "0123456789", "bank_code": "058", "bank": "GTBank"})]
    online(env)
    assert len(env.squad.calls) == 1                                   # the same account isn't linked twice
    online(env, account_number="0123456780")
    assert len(env.squad.calls) == 2 and len(run(accounts.get(env.db, "b1"))["history"]) == 3
    assert env.put("/checkout-settings/payouts", json={"on": False}).json()["on"] is False
    for bad in ({"bank_code": "999"}, {"account_number": "123"}, {"account_name": " "}):
        assert env.put("/checkout-settings/payouts", json={**PAYOUT, **bad}).status_code == 400


def test_staff_can_neither_change_nor_read_the_account(env, monkeypatch):
    from app.services.AgencyService import AgencyService
    online(env)

    async def no(*a):
        return False
    monkeypatch.setattr(AgencyService, "is_agency_admin", no)
    env.who["agency_id"] = "a1"
    assert env.put("/checkout-settings/payouts", json={**PAYOUT, "account_number": "9999999999"}).status_code == 403
    got = env.get("/checkout-settings/payouts").json()
    assert got["account_number"] == "•••• 6789" and not got["can_edit"]


def test_an_account_squad_wont_link_still_works_in_test_mode_and_says_so(env):
    env.squad.linking = False
    got = online(env)
    assert got["on"] and not got["linked"] and "isn't linked yet" in got["problem"]


def test_an_account_squad_refused_is_linked_later_by_itself(env):
    env.squad.linking = False
    online(env)
    calls = len(env.squad.calls)
    assert run(accounts.retry_links(env.db)) == 0 and len(env.squad.calls) == calls          # not again within the hour
    later = utcnow() + accounts.LINK_AGAIN + timedelta(minutes=1)
    assert run(accounts.retry_links(env.db, later)) == 0 and len(env.squad.calls) == calls + 1  # Squad still refusing
    assert run(accounts.retry_links(env.db, later)) == 0 and len(env.squad.calls) == calls + 1  # and it waits again
    env.squad.linking = True
    assert run(accounts.retry_links(env.db, later + accounts.LINK_AGAIN + timedelta(minutes=1))) == 1
    got = env.get("/checkout-settings/payouts").json()
    assert got["linked"] and got["problem"] == ""
    assert run(accounts.retry_links(env.db, later + 5 * accounts.LINK_AGAIN)) == 0          # linked shops are left alone


def test_a_shop_switched_off_is_not_linked_behind_its_back(env):
    env.squad.linking = False
    online(env)
    env.put("/checkout-settings/payouts", json={"on": False})
    env.squad.linking = True
    assert run(accounts.retry_links(env.db, utcnow() + 2 * accounts.LINK_AGAIN)) == 0


@pytest.mark.parametrize("bank", ["999992", "50515", "999991"])
def test_shops_can_be_paid_into_opay_moniepoint_and_palmpay(env, bank):
    got = online(env, bank_code=bank)
    assert got["linked"] and env.squad.calls[-1][1]["bank_code"] == bank
    assert {b["name"] for b in got["banks"]} >= {"OPay", "Moniepoint MFB", "PalmPay"}


@pytest.mark.parametrize("app_env,key,there", [("development", "sandbox_sk_a", True), ("production", "sandbox_sk_a", False), ("", "sandbox_sk_a", False),
                                               ("development", "live_sk_a", False)])
def test_test_money_never_reaches_production_and_live_keys_are_refused(monkeypatch, app_env, key, there):
    monkeypatch.setenv("APP_ENV", app_env)
    monkeypatch.setattr(squad.settings, "SQUAD_SANDBOX_SECRET_KEY", key)
    assert (run(squad.current()) is not None) is there


@pytest.mark.parametrize("app_env,key,live", [("production", "sk_live_a", True), ("", "sk_live_a", True), ("production", "", None),
                                              ("production", "sandbox_sk_a", None), ("development", "sk_live_a", None)])
def test_production_takes_real_money_with_the_live_key_only(monkeypatch, app_env, key, live):
    monkeypatch.setenv("APP_ENV", app_env)
    monkeypatch.setattr(squad.settings, "SQUAD_SANDBOX_SECRET_KEY", "")
    monkeypatch.setattr(squad.settings, "SQUAD_LIVE_SECRET_KEY", key)
    monkeypatch.setattr(squad, "_read_key", lambda: "")
    squad._KEY.update(value="", at=0.0)
    got = run(squad.current())
    if live is None:
        assert got is None
    else:
        assert got is not None and got.test is False and got._url == squad.LIVE_URL


def test_the_test_bank_refuses_real_money():
    with pytest.raises(squad.PaymentError):
        run(squad.Squad("sk_live_a", live=True).pretend("0123456789", 500_000))


# ── card and USSD ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("method", ["card", "ussd"])
def test_card_and_ussd_open_squads_page_and_only_squads_answer_pays_the_order(env, method):
    shoe, oid, url, body = placed(env)
    assert body["pay"]["state"] == "ready" and body["pay"]["online"]["methods"] == ["transfer", "any"]
    got = pay(env, url, method).json()
    ref = ref_of(env, got)
    path, sent = env.squad.calls[-1]
    assert sent["amount"] == 4_500_000 and sent["payment_channels"] == [method] and sent["sub_merchant_id"] == "AGG1"
    assert sent["callback_url"].startswith("https://shop.test/order/?t=")
    assert pay(env, url, method).json()["pay_url"] == got["pay_url"]                 # a second tap is the same payment
    # a webhook that claims success changes nothing while Squad itself says pending
    claim = {"Event": "charge_successful", "TransactionRef": ref, "Body": {"transaction_status": "Success", "amount": 4_500_000}}
    assert env.post("/checkout/webhooks/squad", json=claim).status_code == 200
    assert env.get(url).json()["payment_status"] == "pending"
    env.squad.pages[ref]["transaction_status"] = "Success"
    env.post("/checkout/webhooks/squad", json=claim)
    env.post("/checkout/webhooks/squad", json=claim)
    order = get(env, oid)
    assert order["payment_status"] == "paid" and order["paid_amount"] == 4_500_000 and order["uri_fee"] == 90_000
    assert [p["method"] for p in order["payments"] if p["status"] == "paid"] == [method]
    assert [t for t, _ in env.alerts].count(f"Test payment for {order['order_number']}") <= 1
    assert env.get(url).json()["pay"] is None and stock_of(env, shoe["id"])["on_hand"] == 1


def test_pay_online_opens_the_full_page_with_every_channel(env):
    """"Pay online" (any) sends the customer to Squad's page offering every channel at once — card,
    transfer, OPay/PalmPay and USSD — so a dead card channel never dead-ends them."""
    _, oid, url, body = placed(env)
    assert body["pay"]["online"]["methods"] == ["transfer", "any"]
    got = pay(env, url, "any").json()
    assert got["pay_url"].startswith("https://")
    assert env.squad.calls[-1][1]["payment_channels"] == ["card", "transfer", "ussd"]
    assert ref_of(env, pay(env, url, "any").json()) == ref_of(env, got)    # a second tap is the same payment


def test_coming_back_to_pay_on_an_untouched_page_gets_a_fresh_one(env, monkeypatch):
    # Staging 23 Dec: Squad's page said "Invalid link" while Squad still called it pending, and Pay kept handing it back.
    _, oid, url, _ = placed(env)
    first = ref_of(env, pay(env, url, "card").json())
    env.squad.pages[first]["transaction_type"] = "none"
    assert ref_of(env, pay(env, url, "card").json()) == first            # a double tap is still the same payment
    monkeypatch.setattr(flow, "FRESH_AFTER", timedelta(0))
    second = ref_of(env, pay(env, url, "card").json())
    assert second != first
    # the old page is still watched: paying on it after all still counts
    env.squad.pages[first]["transaction_status"] = "Success"
    assert env.get(url).json()["payment_status"] == "paid"


def test_a_page_squad_calls_abandoned_is_replaced_too(env, monkeypatch):
    monkeypatch.setattr(flow, "FRESH_AFTER", timedelta(0))
    _, _, url, _ = placed(env)
    first = ref_of(env, pay(env, url, "card").json())
    env.squad.pages[first].update(transaction_status="abandoned", transaction_type="none")
    assert ref_of(env, pay(env, url, "card").json()) != first


def test_a_page_someone_started_paying_on_is_kept(env, monkeypatch):
    monkeypatch.setattr(flow, "FRESH_AFTER", timedelta(0))
    _, _, url, _ = placed(env)
    first = ref_of(env, pay(env, url, "card").json())
    env.squad.pages[first]["transaction_type"] = "Card"
    assert ref_of(env, pay(env, url, "card").json()) == first
    env.squad.up = False                                                 # no clear answer from Squad: keep it too
    assert ref_of(env, pay(env, url, "card").json()) == first


def test_a_failed_card_can_be_tried_again(env):
    _, oid, url, _ = placed(env)
    ref = ref_of(env, pay(env, url, "card").json())
    env.squad.pages[ref]["transaction_status"] = "Failed"
    got = env.get(url).json()
    assert got["pay"]["online"]["last"] == "failed" and got["due_amount"] == 4_500_000
    second = ref_of(env, pay(env, url, "card").json())
    assert second != ref
    env.squad.pages[second]["transaction_status"] = "Success"
    assert env.get(url).json()["payment_status"] == "paid"


def test_squad_being_down_never_fails_a_payment_or_the_page(env):
    _, oid, url, _ = placed(env)
    ref = ref_of(env, pay(env, url, "card").json())
    env.squad.pages[ref]["transaction_status"] = "Success"
    env.squad.up = False
    assert env.get(url).json()["payment_status"] == "pending"
    assert pay(env, url, "ussd").status_code == 502
    env.squad.up = True
    assert env.get(url).json()["payment_status"] == "paid"


def test_the_background_check_finds_a_payment_nobody_waited_for(env):
    _, oid, url, _ = placed(env)
    ref = ref_of(env, pay(env, url, "card").json())
    env.squad.pages[ref]["transaction_status"] = "Success"
    assert run(flow.sweep(env.db)) == 0                                  # not due yet
    run(env.db[PAYMENTS].update_one({"reference": ref}, {"$set": {"online.next_check_at": utcnow() - timedelta(seconds=1)}}))
    assert run(flow.sweep(env.db)) == 1 and get(env, oid)["payment_status"] == "paid"
    assert run(flow.sweep(env.db)) == 0


def test_an_order_outlives_the_payment_it_offered(env):
    _, oid, url, _ = placed(env)
    run(env.db.orders.update_one({"_id": oid}, {"$set": {"payment_due_at": utcnow() + timedelta(minutes=1)}}))
    pay(env, url, "transfer")
    assert run(service.expire_due(env.db, now=utcnow() + timedelta(minutes=35))) == 0
    assert run(service.expire_due(env.db, now=utcnow() + timedelta(minutes=45))) == 1


def test_paying_twice_keeps_both_payments_and_owes_the_extra_back(env):
    _, oid, url, _ = placed(env)
    refs = [ref_of(env, pay(env, url, m).json()) for m in ("card", "ussd")]
    for r in refs:
        env.squad.pages[r]["transaction_status"] = "Success"
        env.post("/checkout/webhooks/squad", json={"TransactionRef": r})
    order = get(env, oid)
    assert order["paid_amount"] == 9_000_000 and order["overpaid_amount"] == 4_500_000 and order["refund_due"] and order["uri_fee"] == 90_000


# ── transfer ─────────────────────────────────────────────────────────────────

def test_a_transfer_gets_its_own_account_number_for_the_exact_amount(env):
    env.squad.pool = 0                                                   # the first try adds an account to the pool
    _, oid, url, _ = placed(env)
    got = pay(env, url, "transfer").json()
    acc = got["pay"]["online"]["account"]
    assert got["pay_url"] == "" and acc["amount"] == 4_500_000 and acc["bank_name"] == "GTBank" and len(acc["account_number"]) == 10
    assert pay(env, url, "transfer").json()["pay"]["online"]["account"] == acc
    assert env.get(url).json()["payment_status"] == "pending"
    done = env.post(f"{url}/pay/test-transfer").json()
    assert done["payment_status"] == "paid" and done["paid_amount"] == 4_500_000
    assert env.post(f"{url}/pay/test-transfer").status_code == 409


def test_a_tester_pays_the_number_squads_own_page_showed(env):
    env.squad.dva = False                                                # staging 24 Dec 2026: "No account allocation yet"
    _, oid, url, _ = placed(env)
    got = pay(env, url, "transfer").json()
    assert got["pay_url"] and got["pay"]["online"]["account"] is None and got["pay"]["online"]["test_page"] is True
    env.squad.page_numbers["2286184394"] = ref_of(env, got)
    assert env.post(f"{url}/pay/test-transfer").status_code == 400                       # it needs the number
    assert env.post(f"{url}/pay/test-transfer", json={"account_number": "1111111111"}).status_code == 502
    assert env.get(url).json()["payment_status"] == "pending"
    done = env.post(f"{url}/pay/test-transfer", json={"account_number": "2286 184 394"}).json()
    assert done["payment_status"] == "paid" and done["paid_amount"] == 4_500_000
    assert env.post(f"{url}/pay/test-transfer", json={"account_number": "2286184394"}).status_code == 409


def test_a_live_page_never_offers_the_test_transfer(env, monkeypatch):
    env.squad.dva = False
    _, oid, url, _ = placed(env)
    got = pay(env, url, "transfer").json()
    env.squad.page_numbers["2286184394"] = ref_of(env, got)
    monkeypatch.setattr(squad.Squad, "test", False)
    assert env.get(url).json()["pay"]["online"].get("test_page") in (False, None)
    assert env.post(f"{url}/pay/test-transfer", json={"account_number": "2286184394"}).status_code == 409
    assert env.get(url).json()["payment_status"] == "pending"


def test_a_wrong_amount_goes_back_and_is_never_counted(env):
    _, oid, url, _ = placed(env)
    pay(env, url, "transfer")
    list(env.squad.accounts.values())[-1].append("MISMATCH")
    got = env.get(url).json()
    assert got["payment_status"] != "paid" and got["paid_amount"] == 0
    assert got["pay"]["online"]["last"] == "returned" and got["pay"]["online"]["account"] is None


def test_without_one_time_accounts_a_transfer_uses_squads_page(env):
    env.squad.dva = False
    _, oid, url, _ = placed(env)
    got = pay(env, url, "transfer").json()
    # every way on Squad's page: on its own, transfer is refused there ("invalid transaction type", staging 23 Dec)
    assert got["pay_url"].startswith("https://") and env.squad.calls[-1][1]["payment_channels"] == ["card", "transfer", "ussd"]


def test_an_account_expecting_another_amount_is_never_shown(env, monkeypatch):
    real = env.squad.__class__.__call__

    def wrong(self, req):
        res = real(self, req)
        if req.url.path.endswith("initiate-dynamic-virtual-account"):
            data = res.json()
            data["data"]["expected_amount"] = "4500000.00"
            return httpx.Response(200, json=data)
        return res
    monkeypatch.setattr(Bank, "__call__", wrong)
    _, oid, url, _ = placed(env)
    got = pay(env, url, "transfer").json()
    assert got["pay"]["online"]["account"] is None and got["pay_url"].startswith("https://")


def test_a_changed_total_gets_a_new_account(env):
    _, oid, url, _ = placed(env)
    first = pay(env, url, "transfer").json()["pay"]["online"]["account"]
    env.post(f"/orders/{oid}/adjustments", json={"kind": "discount", "amount": 500_000, "reason": "Loyal"})
    assert env.get(url).json()["pay"]["online"]["account"] is None
    second = pay(env, url, "transfer").json()["pay"]["online"]["account"]
    assert second["amount"] == 4_000_000 and second["account_number"] != first["account_number"]


# ── who can and can't ────────────────────────────────────────────────────────

def test_nothing_online_unless_the_business_turned_it_on(env):
    bank(env)
    _, order, url = start(env)
    details(env, url)
    body = place(env, url).json()
    assert body["pay"]["online"] is None and body["pay"]["methods"] == [] and body["pay"]["state"] == "unavailable"
    assert pay(env, url, "card").status_code == 409 and not env.squad.calls


def test_no_paying_before_placing_or_with_an_unknown_method(env):
    online(env)
    _, order, url = start(env)
    assert pay(env, url, "card").status_code == 409
    details(env, url)
    place(env, url)
    assert pay(env, url, "crypto").status_code == 400


def test_a_webhook_for_something_else_is_left_alone(env):
    for payload in ({"TransactionRef": "URI_abc_PRO"}, {"TransactionRef": "ORD-00099-deadbeef-123456"}, [], {"Body": "x"}):
        assert run(flow.heard(env.db, payload)) is False
    assert env.post("/checkout/webhooks/squad", content=b"{bad").status_code == 400


# ── Uri's fee ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("subtotal,discount,delivery,refunded,want", [
    (4_500_000, 0, 0, 0, 90_000), (4_500_000, 500_000, 300_000, 0, 80_000), (50_000_000, 0, 0, 0, 200_000),
    (4_500_000, 0, 0, 4_500_000, 0), (4_500_000, 0, 0, 2_250_000, 45_000)])
def test_the_fee_is_on_items_capped_and_given_back(subtotal, discount, delivery, refunded, want):
    total = subtotal - discount + delivery
    order = {"subtotal": subtotal, "discount_total": discount, "total": total, "paid_amount": total, "refunded_amount": refunded, "currency": "NGN"}
    assert fee.uri_fee(order, total) == want
    assert fee.uri_fee(order, 0) == 0


# ── in the chat ──────────────────────────────────────────────────────────────

def test_the_account_number_goes_under_janes_message_and_she_never_writes_it(env):
    _, oid, url, _ = placed(env)
    order = run(service.get_order(env.db, "b1", oid))
    block = run(order_flow.chat_details(env.db, order))
    number = env.get(url).json()["pay"]["online"]["account"]["account_number"]
    assert block.startswith("TEST PAYMENT") and "exactly ₦45,000" in block and number in block and "—" not in block
    sources = [order_flow._source("CONFIRMED", link="https://shop.test/order/?t=abc", pay=block)]
    text = links.add_link("Great, your order is confirmed! https://shop.test/order/?t=abc", sources)
    assert text == f"Great, your order is confirmed!\n\n{block}\n\nOr pay by card or USSD here:\nhttps://shop.test/order/?t=abc"
    assert number not in sources[0]["text"]


def test_no_account_number_when_squad_has_none_and_the_link_still_goes(env):
    env.squad.dva = False
    _, oid, url, _ = placed(env)
    assert run(order_flow.chat_details(env.db, run(service.get_order(env.db, "b1", oid)))) == ""
    env.squad.up = False
    assert run(order_flow.chat_details(env.db, run(service.get_order(env.db, "b1", oid)))) == ""


def test_online_payments_count_as_payment_details(env):
    assert not business.is_set(run(business.load(env.db, "b1")), "payments")
    online(env)
    got = run(business.load(env.db, "b1"))
    assert business.is_set(got, "payments") and "automatically" in business.sources(got)[0]["text"]


def test_the_team_is_told_once_when_the_money_arrives(env, monkeypatch):
    told = []

    async def tell(db, order, title, text):
        told.append((title, text))
    monkeypatch.setattr("app.agents.checkout.service._tell_team", tell)
    _, oid, url, _ = placed(env)
    pay(env, url, "transfer")
    env.post(f"{url}/pay/test-transfer")
    env.get(url)
    n = get(env, oid)["order_number"]
    assert told[1:] == [(f"Test payment for {n}", "₦45,000 received and confirmed. You can prepare the order.")]
    assert "told when the payment arrives" in told[0][1]


def test_saying_yes_in_the_chat_gives_the_account_number(env):
    online(env)
    _, order, _ = start(env)
    got = run(order_flow._accept(env.db, "b1", run(service.get_order(env.db, "b1", order["id"]))))[0]
    assert "exactly ₦45,000" in got["pay_details"] and "added under your message" in got["text"] and "team" not in got["text"].split("next step:")[1][:200]
