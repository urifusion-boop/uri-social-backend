"""Paying online through Paystack: only Paystack's own answer marks an order paid, and the split sends Uri's cut
straight to Uri's own account, so the fee ledger never bills the shop again for it.

Paystack is built alongside Squad. These tests never touch Squad, and the Squad tests never touch Paystack: the
two providers share only the interface in payments/base.py."""
import json
from datetime import timedelta

import httpx
import pytest

from app.agents.catalog.models import utcnow
from app.agents.checkout import fees, switches
from app.agents.checkout.payments import accounts, base, fee, flow, paystack
from app.agents.checkout.router import settings_router
from app.agents.orders.models import PAID, PAYMENTS
from tests.test_checkout import details, env as checkout_env, orders_env, place, start  # noqa: F401

PAYOUT = {"on": True, "bank_code": "058", "account_number": "0123456789", "account_name": "Naya Hair Ltd"}


class Paybank:
    """Paystack's API, as its documentation describes it."""

    def __init__(self):
        self.calls, self.txns, self.subaccounts = [], {}, []   # txns: reference -> {status, amount}
        self.linking = self.up = self.resolvable = True
        self.dead_channels = set()             # channels the account can't process (e.g. card not switched on)

    def __call__(self, req: httpx.Request) -> httpx.Response:
        body, path = json.loads(req.content or b"{}"), req.url.path
        self.calls.append((path, body))
        assert req.url.host == "api.paystack.co" and req.headers["authorization"] == "Bearer sk_test_x"
        ok = lambda data: httpx.Response(200, json={"status": True, "message": "ok", "data": data})
        no = lambda code, why: httpx.Response(code, json={"status": False, "message": why, "data": {}})
        if not self.up:
            raise httpx.ConnectTimeout("down")
        if path == "/bank/resolve":
            return ok({"account_name": "Naya Hair Ltd", "account_number": req.url.params.get("account_number")}) \
                if self.resolvable else no(400, "Account details are invalid")
        if path == "/subaccount":
            if req.method == "GET":                # the reuse check: sub-accounts already made
                return ok(list(self.subaccounts))
            if not self.linking:
                return no(400, "Could not resolve account")
            code = f"ACCT_shop{len(self.subaccounts) + 1}"
            self.subaccounts.append({"subaccount_code": code, "account_number": body.get("account_number"),
                                     "settlement_bank": body.get("settlement_bank")})
            return ok({"subaccount_code": code})
        if path == "/transaction/initialize":
            asked = body.get("channels")
            if asked and self.dead_channels and all(c in self.dead_channels for c in asked):
                return no(400, "No active channel to process transaction. Please contact merchant")
            self.txns[body["reference"]] = {"status": "abandoned", "amount": body["amount"]}
            return ok({"authorization_url": f"https://checkout.paystack.com/{body['reference']}",
                       "access_code": "ac_x", "reference": body["reference"]})
        if path.startswith("/transaction/verify/"):
            ref = path.rsplit("/", 1)[1]
            if ref not in self.txns:
                return no(404, "Transaction reference not found")
            t = self.txns[ref]
            return ok({"status": t["status"], "reference": ref, "amount": t["amount"], "currency": "NGN", "fees": 7_500})
        raise AssertionError(path)


@pytest.fixture()
def env(checkout_env, monkeypatch):
    e = checkout_env
    e.app.include_router(settings_router)
    e.paystack = Paybank()

    async def provider():
        return paystack.Paystack("sk_test_x", httpx.MockTransport(e.paystack))
    monkeypatch.setattr(accounts, "provider", provider)
    monkeypatch.setattr(fees, "LOOK_AGAIN", timedelta(0))
    monkeypatch.setattr(flow, "LOOK_AGAIN", timedelta(0))
    return e


def online(env, **over):
    res = env.put("/checkout-settings/payouts", json={**PAYOUT, **over})
    assert res.status_code == 200, res.text
    return res.json()


def paid_order(env, price=45000, fees_on=False):
    run = __import__("tests.test_orders_scenarios", fromlist=["run"]).run
    if not fees_on:
        run(switches.save(env.db, "b1", {"fees_on_customer": False}, "owner"))
    online(env)
    from tests.test_orders import item
    from app.agents.catalog.models import utcnow
    shoe = item(env, sku=f"P{utcnow().timestamp()}", price=price, initial_quantity=5)
    _, order, url = start(env, shoe=shoe)
    details(env, url)
    place(env, url)
    body = env.post(f"{url}/pay", json={"method": "card"}).json()
    ref = body["pay_url"].rsplit("/", 1)[1]
    return order, url, ref


def run(c):
    import asyncio
    return asyncio.run(c)


# ── the selector keeps the two providers apart ────────────────────────────────

def test_the_selector_returns_paystack_only_with_a_matching_key(monkeypatch):
    monkeypatch.setattr(accounts.settings, "PAYMENTS_PROVIDER", "paystack")
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setattr(paystack.settings, "PAYSTACK_SECRET_KEY", "sk_test_x")
    assert run(accounts.provider()).name == "paystack"
    monkeypatch.setattr(paystack.settings, "PAYSTACK_SECRET_KEY", "sk_live_x")   # a live key on staging is refused
    assert run(accounts.provider()) is None
    monkeypatch.setattr(paystack.settings, "PAYSTACK_SECRET_KEY", "")
    assert run(accounts.provider()) is None


def test_squad_is_the_default_and_paystack_is_opt_in(monkeypatch):
    monkeypatch.setattr(accounts.settings, "PAYMENTS_PROVIDER", "squad")
    monkeypatch.setattr(paystack.settings, "PAYSTACK_SECRET_KEY", "sk_test_x")
    # The selector doesn't even look at Paystack unless it is chosen.
    import app.agents.checkout.payments.squad as sq
    monkeypatch.setattr(sq, "current", lambda: _async("squad-sentinel"))
    assert run(accounts.provider()) == "squad-sentinel"


async def _async(v):
    return v


# ── setting the shop's account up ─────────────────────────────────────────────

def test_a_shop_links_a_paystack_subaccount(env):
    got = online(env)
    assert got["on"] and got["linked"] and got["test"]
    assert env.paystack.calls == [("/bank/resolve", {}),
                                  ("/subaccount", {}),      # the reuse check: nothing to reuse yet
                                  ("/subaccount", {"business_name": "The shop", "settlement_bank": "058",
                                                   "account_number": "0123456789", "percentage_charge": 0})]
    online(env)
    assert len(env.paystack.calls) == 3, "the same account isn't resolved or linked twice"


def test_a_retry_reuses_the_subaccount_already_made_instead_of_making_a_duplicate(env):
    # A slow or lost response can leave a sub-account created at Paystack even when the save looked like it
    # failed, so the shop stays unlinked. The next save must reuse that sub-account, not pile up a duplicate.
    env.paystack.subaccounts.append(
        {"subaccount_code": "ACCT_already", "account_number": "0123456789", "settlement_bank": "058"})
    got = online(env)
    assert got["on"] and got["linked"]
    payout = run(env.db[accounts.PAYOUTS].find_one({"workspace_id": "b1"}))
    assert payout["payee"] == "ACCT_already", "the existing sub-account is reused"
    assert not any(p == "/subaccount" and b for p, b in env.paystack.calls), "no new sub-account was created"
    assert len(env.paystack.subaccounts) == 1, "no duplicate sub-account"


def test_unlinking_forgets_the_account_so_a_fresh_one_can_be_linked(env):
    online(env)                                            # linked to ACCT_shop1
    assert env.get("/checkout-settings/payouts").json()["linked"]
    gone = env.delete("/checkout-settings/payouts")
    assert gone.status_code == 200
    v = gone.json()
    assert not v["on"] and not v["linked"] and v["account_number"] == "" and v["account_name"] == ""
    payout = run(env.db[accounts.PAYOUTS].find_one({"workspace_id": "b1"}))
    assert payout["payee"] == "" and payout["bank_code"] == "", "the account is forgotten"
    got = online(env)                                      # a fresh account can be linked again
    assert got["on"] and got["linked"]


def test_an_account_paystack_wont_link_still_works_in_test_mode(env):
    env.paystack.linking = False
    got = online(env)
    assert got["on"] and not got["linked"] and "isn't linked yet" in got["problem"]


def test_the_name_is_looked_up_from_the_number(env):
    # The screen asks who the account belongs to as the number is typed, so nobody copies the name wrong.
    res = env.get("/checkout-settings/payouts/resolve?bank_code=058&account_number=0123456789")
    assert res.status_code == 200 and res.json()["account_name"] == "Naya Hair Ltd"


def test_a_wrong_number_says_the_account_wasnt_found(env):
    env.paystack.resolvable = False
    res = env.get("/checkout-settings/payouts/resolve?bank_code=058&account_number=0123456789")
    assert res.status_code == 404 and "couldn't find" in res.json()["detail"].lower()


def test_the_stored_name_is_the_one_from_the_bank_not_what_was_typed(env):
    online(env, account_name="typo i made")                # the person mistyped the account name
    payout = run(env.db[accounts.PAYOUTS].find_one({"workspace_id": "b1"}))
    assert payout["account_name"] == "Naya Hair Ltd", "the real name from the bank is kept, not the typo"


# ── paying, and only on Paystack's word ───────────────────────────────────────

def test_only_paystacks_answer_marks_the_order_paid(env):
    order, url, ref = paid_order(env)
    # A forged webhook claiming success changes nothing: the order is still unpaid.
    env.post("/checkout/webhooks/paystack", json={"event": "charge.success", "data": {"reference": ref, "status": "success"}})
    assert env.get(url).json()["payment_status"] == "pending"
    # Only when Paystack itself says success does the order become paid.
    env.paystack.txns[ref]["status"] = "success"
    assert env.get(url).json()["payment_status"] == "paid"


def test_the_split_sends_uris_cut_to_uri_and_the_ledger_doesnt_bill_it_again(env):
    order, url, ref = paid_order(env, price=45000)          # items N45,000 -> Uri's 2% = N900 = 90,000 kobo
    init = next(b for p, b in env.paystack.calls if p == "/transaction/initialize")
    assert init["subaccount"] == "ACCT_shop1" and init["bearer"] == "subaccount"
    assert init["transaction_charge"] == 90_000, "Uri's cut is split off to Uri's own account at the bank"
    env.paystack.txns[ref]["status"] = "success"
    assert env.get(url).json()["payment_status"] == "paid"
    row = run(env.db[PAYMENTS].find_one({"order_id": order["id"], "status": PAID}))
    assert row["online"]["fee_taken"] == 90_000, "the checkout records what Paystack already moved"
    for _ in range(3):
        run(fees.sync(env.db, "b1", order["id"]))
    owed = env.get("/checkout-settings/fees").json()
    assert owed["balance"] == 0, "Uri's cut was already taken at the bank, so the shop owes nothing more"


def test_a_shop_linked_under_squad_is_re_linked_to_paystack_by_itself(env):
    # After an environment is switched from Squad to Paystack, a shop still carries its Squad account_id. The
    # background re-link must notice the stale code (not a Paystack "ACCT_...") and make the shop a Paystack
    # sub-account by itself, so nobody re-saves their bank and the next payment splits correctly.
    online(env)                                             # links a Paystack sub-account (ACCT_shop1) for b1
    run(env.db[accounts.PAYOUTS].update_one({"workspace_id": "b1"}, {"$set": {"payee": "9900112233"}}))  # a Squad-style id
    assert not (run(accounts.provider())).owns_payee("9900112233") and (run(accounts.provider())).owns_payee("ACCT_x")
    later = utcnow() + accounts.LINK_AGAIN + timedelta(minutes=1)
    assert run(accounts.retry_links(env.db, later)) == 1
    payout = run(env.db[accounts.PAYOUTS].find_one({"workspace_id": "b1"}))
    assert payout["payee"] == "ACCT_shop1", "the shop now has a Paystack sub-account, not the old Squad id"
    assert run(accounts.retry_links(env.db, later + 5 * accounts.LINK_AGAIN)) == 0, "a Paystack-linked shop is left alone"


def test_verify_counts_the_delivery_fee_moved_to_uri_not_only_the_commission(env):
    # On a Uri-delivered order flow.start sets one transaction_charge = the 2% commission plus the delivery fee,
    # and records the two parts (online.split and online.delivery) on the attempt. verify must report the whole
    # amount that already landed in Uri's account; reading only the commission would make the delivery fee look
    # like the shop's money and leave delivery_taken at 0.
    env.paystack.txns["REFDLV"] = {"status": "success", "amount": 1_064_000}
    provider = run(accounts.provider())
    attempt = {"reference": "REFDLV", "currency": "NGN", "online": {"split": 10_000, "delivery": 528_000}}
    verdict = run(provider.verify(attempt))
    assert verdict.state == PAID
    assert verdict.split == 538_000, "commission (N100) + delivery (N5,280) both already moved to Uri"


# ── the fee shape is the provider's, not baked into shared code ────────────────

def test_cost_shape_matches_each_providers_pricing():
    # Squad: 1.2%, capped N1,500. Paystack: 1.5% + N100 (waived under N2,500), capped N2,000.
    from app.agents.checkout.payments.squad import Squad
    assert base.cost(500_000, Squad.FEE) == 6_000 and base.cost(20_000_000, Squad.FEE) == 150_000
    assert base.cost(100_000, paystack.Paystack.FEE) == 1_500, "under N2,500: no flat N100"
    assert base.cost(500_000, paystack.Paystack.FEE) == 7_500 + 10_000, "1.5% + N100"
    assert base.cost(20_000_000, paystack.Paystack.FEE) == 200_000, "capped at N2,000"
    assert base.cost(100_000, {}) == 0 and base.cost(100_000, None) == 0


def test_shared_code_names_no_concrete_provider():
    """Removing a provider is deleting its file and its line in the selector, nothing else."""
    import pathlib
    root = pathlib.Path(flow.__file__).resolve().parents[1]      # app/agents/checkout
    for name in ("fees.py", "service.py", "money_in.py", "switches.py", "insights.py",
                 "payments/flow.py", "payments/fee.py"):
        text = (root / name).read_text()
        for bad in ("import squad", "import paystack", "squad.", "paystack.", "from .squad", "from .paystack"):
            assert bad not in text, f"{name} reaches for a concrete provider: {bad!r}"


# ── a way to pay the account can't process doesn't dead-end the customer ──────

def test_card_off_falls_back_to_a_working_page(env):
    """When the account can't process the channel the customer picked (card not switched on yet),
    Paystack answers 'No active channel'. We don't error out: we re-open the page letting Paystack
    offer every channel that IS live, so the customer still gets a working page."""
    env.paystack.dead_channels = {"card"}
    prov = run(accounts.provider())
    ask = base.Ask(reference="REF-card", amount=45_000, currency="NGN", method="card", email="c@x.com")
    offer = run(prov.start(ask))
    assert offer.url.startswith("https://")                      # a working page, not an error
    inits = [b for p, b in env.paystack.calls if p == "/transaction/initialize"]
    assert len(inits) == 2                                       # card-only refused, then retried
    assert inits[0].get("channels") == ["card"]
    assert "channels" not in inits[1]                            # the retry lets Paystack show every live channel


def test_a_live_channel_opens_on_the_first_try(env):
    """No needless retry when the chosen channel works: one call, and it keeps the channel limit."""
    prov = run(accounts.provider())
    ask = base.Ask(reference="REF-ok", amount=45_000, currency="NGN", method="card", email="c@x.com")
    offer = run(prov.start(ask))
    assert offer.url.startswith("https://")
    inits = [b for p, b in env.paystack.calls if p == "/transaction/initialize"]
    assert len(inits) == 1 and inits[0].get("channels") == ["card"]


def test_a_real_failure_still_raises(env):
    """The fallback is only for 'no active channel' — a genuine error is not swallowed."""
    env.paystack.up = False                                      # the API is down
    prov = run(accounts.provider())
    ask = base.Ask(reference="REF-down", amount=45_000, currency="NGN", method="card", email="c@x.com")
    with pytest.raises(base.PaymentError):
        run(prov.start(ask))
