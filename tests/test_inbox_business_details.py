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
    assert d["payments"]["account_number"] == "0123 456 789" and d["payments"]["bank_name"] == "GTBank"
    assert d["payments"]["payment_link"] == "https://paystack.com/pay/np"
    assert d["returns"]["policy"].startswith("Exchanges") and business.is_set(d, "payments")
    assert not business.is_set(d, "delivery")


def test_jane_can_quote_the_payment_details_exactly(db):
    run(business.save(db, WS, {"payments": {"bank_name": "GTBank", "account_name": "Naomi's Prestige",
                                            "account_number": "0123456789", "note": "Send proof of payment here."}}))
    src = business.sources(run(business.load(db, WS)), "Naomi's Prestige")
    pay = next(s for s in src if s["id"] == "business:payments")
    assert "GTBank" in pay["text"] and "0123456789" in pay["text"] and "proof of payment" in pay["text"]
    assert pay["approved"] and not agent.foreign_contacts("Pay to GTBank 0123456789", src)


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


def test_a_question_already_answered_by_the_details_is_not_noted(db):
    run(business.save(db, WS, {"payments": {"account_number": "0123456789"}}))
    assert run(business.note_asks(db, WS, "c1", "Where can I pay?", run(business.load(db, WS)))) == []


def test_the_checklist_shows_what_is_missing_and_what_customers_asked(db):
    run(db[CHANNEL_ACCOUNTS].insert_one({"workspace_id": WS, "platform": "whatsapp"}))
    run(db["catalog_items"].insert_one({"business_id": WS, "status": "active", "name": "Bonestraight", "images": []}))
    run(business.note_asks(db, WS, "c1", "Where can I pay?", run(business.load(db, WS))))
    c = run(business.checklist(db, WS))
    by = {i["key"]: i for i in c["items"]}
    assert by["channels"]["done"] and by["products"]["done"] and by["products"]["detail"] == "1 without a photo"
    assert not by["payments"]["done"] and by["payments"]["important"] and by["payments"]["asked"] == 1
    assert "payments" in c["important_missing"] and c["asked"][0]["section"] == "payments"
    run(business.save(db, WS, {"payments": {"account_number": "0123456789"}}))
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
