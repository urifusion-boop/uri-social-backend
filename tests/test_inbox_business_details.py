"""Business details Jane needs, the "Get Jane ready" checklist, and Jane speaking as the business.

From a real chat on 17 Dec 2026: a customer ready to pay N90,000 was told twice to "message the team",
on the business's own WhatsApp number, because there was nowhere to put payment details."""
import asyncio

import pytest
from mongomock_motor import AsyncMongoMockClient

from app.agents.inbox import agent, business, handover
from app.agents.inbox.entities import CHANNEL_ACCOUNTS

WS = "brnd_personal_u1"


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


@pytest.fixture
def db():
    return AsyncMongoMockClient()["business"]


def test_details_are_saved_cleaned_and_kept_per_section(db):
    run(business.save(db, WS, {"payments": {"bank_name": " GTBank ", "account_name": "Naomi's Prestige",
                                            "account_number": "0123 456 789!", "payment_link": "paystack.com/pay/np"}}))
    run(business.save(db, WS, {"returns": {"policy": "Exchanges within 3 days, unworn."}}))
    d = run(business.load(db, WS))
    bank, link = d["payments"]["methods"]
    assert bank["account_number"] == "0123 456 789" and bank["bank_name"] == "GTBank" and bank["preferred"]
    assert link["type"] == "link" and link["url"] == "https://paystack.com/pay/np"
    assert d["returns"]["policy"].startswith("Exchanges") and not business.is_set(d, "payments"), "only Squad payouts count now"
    assert not business.is_set(d, "delivery")


def online(monkeypatch):
    """Squad payouts set up for the business: the only way its customers pay."""
    from app.agents.checkout.payments import accounts

    async def ready(db, business_id):
        return ("squad", {"on": True})
    monkeypatch.setattr(accounts, "ready", ready)


def test_jane_never_gives_the_shops_own_bank_details(db, monkeypatch):
    """Every payment goes through Squad: saved bank details and notes stay saved but Jane never sees them."""
    run(business.save(db, WS, {"payments": {"bank_name": "GTBank", "account_name": "Naomi's Prestige",
                                            "account_number": "0123456789", "note": "Send proof of payment here."}}))
    assert business.sources(run(business.for_customers(db, WS)), "Naomi's Prestige") == [], "no Squad yet: nothing to say"
    online(monkeypatch)
    src = business.sources(run(business.for_customers(db, WS)), "Naomi's Prestige")
    pay = next(s for s in src if s["id"] == "business:payments")
    assert "0123456789" not in pay["text"] and "GTBank" not in pay["text"] and "proof of payment" not in pay["text"]
    assert "only online" in pay["text"] and "Never give a bank account number" in pay["text"] and "on delivery" in pay["text"]
    assert pay["approved"] and agent.foreign_contacts("Pay to GTBank 0123456789", src), "an account number Jane wrote is caught"


def test_several_methods_any_country_and_currency(db):
    run(business.save(db, WS, {"payments": {"methods": [
        {"type": "bank", "bank_name": "GTBank", "account_name": "Naomi's Prestige", "account_number": "0123456789",
         "currency": "ngn"},
        {"type": "bank", "bank_name": "Barclays", "account_number": "GB29 NWBK 6016 1331 9268 19", "currency": "gbp",
         "extra": "Sort code 60-16-13", "preferred": True},
        {"type": "mobile", "provider": "M-Pesa", "number": "+254 712 345678", "account_name": "Naomi"},
        {"type": "link", "provider": "PayPal", "url": "paypal.me/naomi", "currency": "USD"},
        {"type": "cash", "when": "on delivery in Lagos", "details": "POS available"},
        {"type": "other", "details": ""},  # empty row: dropped
    ]}}))
    p = run(business.load(db, WS))["payments"]
    assert [m["type"] for m in p["methods"]] == ["bank", "bank", "mobile", "link", "cash"]
    assert [m["preferred"] for m in p["methods"]] == [False, True, False, False, False]
    assert p["methods"][1]["currency"] == "GBP" and p["methods"][3]["url"] == "https://paypal.me/naomi"
    text = " ".join(s["text"] for s in business.sources({"payments": {**p, "online": True}}, "Naomi"))
    for bit in ("GB29 NWBK 6016 1331 9268 19", "Sort code 60-16-13", "M-Pesa", "PayPal", "POS available"):
        assert bit not in text, f"{bit}: kept in settings, never given to customers"


@pytest.mark.parametrize("payments", [
    {"methods": [{"type": "cash", "when": "on delivery"}]},
    {"methods": [{"type": "mobile", "provider": "MTN MoMo", "number": "024 123 4567"}]},
    {"note": "We only take cash on delivery."},
])
def test_cash_mobile_money_or_a_note_no_longer_count_as_set_up(db, payments, monkeypatch):
    run(business.save(db, WS, {"payments": payments}))
    assert not business.is_set(run(business.load(db, WS)), "payments")
    online(monkeypatch)
    d = run(business.load(db, WS))
    assert business.is_set(d, "payments")
    assert run(business.note_asks(db, WS, "c1", "How do I pay?", d)) == []


def test_a_bank_row_without_a_number_is_kept_but_not_set_up(db):
    run(business.save(db, WS, {"payments": {"methods": [{"type": "bank", "bank_name": "GTBank"}]}}))
    d = run(business.load(db, WS))
    assert d["payments"]["methods"][0]["bank_name"] == "GTBank" and not business.is_set(d, "payments")


def test_details_saved_before_methods_existed_still_work(db):
    run(db[business.DETAILS].insert_one({"workspace_id": WS, "payments": {
        "bank_name": "GTBank", "account_name": "Naomi's Prestige", "account_number": "0123456789",
        "payment_link": "https://paystack.com/pay/np", "note": "Send proof here."}}))
    d = run(business.load(db, WS))
    assert [m["type"] for m in d["payments"]["methods"]] == ["bank", "link"] and d["payments"]["note"] == "Send proof here."
    run(business.save(db, WS, {"payments": {"note": "Send proof of payment here."}}))
    assert len(run(business.load(db, WS))["payments"]["methods"]) == 2


def test_empty_sections_give_jane_nothing(db):
    assert business.sources(run(business.load(db, WS))) == []


@pytest.mark.parametrize("text", ["Where can I pay?", "Send the account number", "how i go pay?",
                                  "What's your acct no", "I want to pay now", "which bank?"])
def test_asking_how_to_pay_is_recognised(text):
    assert business.wants_to_pay(text)


@pytest.mark.parametrize("text", ["Is there any discount on the hair?", "Do you have the bone straight?", "hello"])
def test_other_questions_are_not_asking_to_pay(text):
    assert not business.wants_to_pay(text)


def test_questions_without_an_answer_set_up_become_a_nudge_once_per_chat(db):
    d = run(business.load(db, WS))
    run(business.note_asks(db, WS, "c1", "Where can I pay?", d))
    run(business.note_asks(db, WS, "c1", "Send the account number", d))
    run(business.note_asks(db, WS, "c2", "Do you deliver to Ibadan?", d))
    run(business.note_asks(db, WS, "c3", "how much is delivery and where can I pay", d))
    assert run(business.recent_asks(db, WS)) == {"payments": 2, "delivery": 2}


def test_a_question_already_answered_by_the_details_is_not_noted(db, monkeypatch):
    online(monkeypatch)
    assert run(business.note_asks(db, WS, "c1", "Where can I pay?", run(business.load(db, WS)))) == []


def test_the_checklist_shows_what_is_missing_and_what_customers_asked(db, monkeypatch):
    run(db[CHANNEL_ACCOUNTS].insert_one({"workspace_id": WS, "platform": "whatsapp"}))
    run(db["catalog_items"].insert_one({"business_id": WS, "status": "active", "name": "Bonestraight", "images": []}))
    run(business.note_asks(db, WS, "c1", "Where can I pay?", run(business.load(db, WS))))
    c = run(business.checklist(db, WS))
    by = {i["key"]: i for i in c["items"]}
    assert by["channels"]["done"] and by["products"]["done"] and by["products"]["detail"] == "1 without a photo"
    assert not by["payments"]["done"] and by["payments"]["important"] and by["payments"]["asked"] == 1
    assert "payments" in c["important_missing"] and c["asked"][0]["section"] == "payments"
    run(business.save(db, WS, {"payments": {"account_number": "0123456789"}}))
    assert "payments" in run(business.checklist(db, WS))["important_missing"], "a bank account isn't a way to pay any more"
    online(monkeypatch)
    c = run(business.checklist(db, WS))
    assert c["asked"] == [] and "payments" not in c["important_missing"]


@pytest.mark.parametrize("reply", [
    "Message our team here for payment details and the next steps.",
    "It means tap this WhatsApp link to open a chat with Naomi's Prestige team.",
    "I don't have the account number here. Please message Naomi's Prestige team for the payment details.",
    "Please contact us on WhatsApp."])
def test_sending_the_customer_elsewhere_is_caught(reply):
    assert agent.sends_them_elsewhere(reply)


@pytest.mark.parametrize("reply", ["Feel free to ask us anything!", "Thanks for messaging us!",
                                   "Let me confirm that for you. We'll get back to you right here shortly.",
                                   "Our team packs every order by hand."])
def test_ordinary_replies_are_left_alone(reply):
    assert not agent.sends_them_elsewhere(reply)


def test_a_draft_that_sends_them_elsewhere_becomes_a_hand_over():
    async def llm(system, user):
        return {"reply": "Message our team here for payment details.", "action": "answer", "confidence": 95,
                "cited": [], "unanswered": []}
    d = run(agent.draft_reply("Where can I pay?", [], [], "dm", "whatsapp", "Naomi's Prestige", llm))
    assert d["action"] == "handoff" and d["handoff_reason"]


def test_a_customer_ready_to_pay_with_no_details_saved_is_an_escalation():
    assert agent.is_escalation({"intent": "purchase"}, "", agent.PAY_WITHOUT_DETAILS)


def test_jane_speaks_as_the_business_when_she_holds_a_reply():
    for line in list(handover.FIXED.values()) + list(handover.FIXED_AGAIN):
        assert "team" not in line.lower() and not agent.sends_them_elsewhere(line)
        assert handover.safe_line(line, "") == line
    assert "You ARE this business" in agent._DRAFT_SYSTEM
