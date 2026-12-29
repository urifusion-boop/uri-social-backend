"""Jane must not pitch on social messages. A "Merry Christmas" comment answered with "what do you
want to order?" was the headline not-smart bug: festive greetings, good wishes and compliments are
warmth, not a buying signal, and get a warm human reply with no sales push. One shared draft path,
so this covers Instagram comments, DMs and WhatsApp at once."""
import asyncio

import pytest

from app.agents.inbox import agent


def run(c):
    return asyncio.get_event_loop().run_until_complete(c)


# ── festive / congratulatory detection ────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "Merry Christmas!", "merry xmas", "Happy new year to you all", "happy new month",
    "Season's greetings", "compliments of the season", "Congratulations!", "congrats on the launch",
    "well done guys", "more grease to your elbow", "God bless you", "Happy birthday",
])
def test_well_wishes_are_recognised(text):
    assert agent.is_well_wish(text)


@pytest.mark.parametrize("text", [
    "how much is the cream", "do you deliver to Ikeja", "I want a refund", "is the red one in stock",
])
def test_real_questions_are_not_well_wishes(text):
    assert not agent.is_well_wish(text)


# ── classification: a festive message is social, not a sale ────────────────────

def test_a_festive_message_labelled_other_becomes_engagement():
    cls = agent.coerce_classification({"intent": "other", "confidence": 50}, "Merry Christmas to everyone at the shop")
    assert cls["intent"] == "engagement"


def test_a_clear_purchase_that_opens_with_a_well_wish_stays_a_purchase():
    cls = agent.coerce_classification({"intent": "purchase", "confidence": 80}, "Happy new year! I want to buy the cream")
    assert cls["intent"] == "purchase"


def test_a_complaint_that_opens_with_well_done_stays_a_complaint():
    cls = agent.coerce_classification({"intent": "complaint", "confidence": 80}, "well done but my order never came")
    assert cls["intent"] == "complaint"


# ── the social note turns the pitch off ───────────────────────────────────────

def test_social_note_fires_only_for_social_intents():
    assert "NOT A BUYING MESSAGE" in agent.social_note("praise", "dm")
    assert "NOT A BUYING MESSAGE" in agent.social_note("engagement", "comment")
    assert agent.social_note("purchase", "dm") == ""
    assert agent.social_note("product_question", "dm") == ""


def test_a_public_comment_gets_the_keep_it_short_line():
    assert "PUBLIC comment" in agent.social_note("engagement", "comment")
    assert "PUBLIC comment" not in agent.social_note("engagement", "dm")


# ── the drafted prompt: no sales goal on a social message, goal on a buying one ─

_GOAL_PHRASE = "move the customer one step forward"


def _system_for(intent: str, kind: str = "comment") -> str:
    seen = {}

    async def llm(system, user):
        seen["system"] = system
        return {"reply": "Merry Christmas to you too!", "cited": [], "confidence": 95, "unanswered": []}

    run(agent.draft_reply("Merry Christmas!", [], [], kind, "instagram", "Shop", llm, intent=intent))
    return seen["system"]


def test_a_social_message_prompt_drops_the_sales_goal_and_adds_the_social_rule():
    sys = _system_for("engagement")
    assert "NOT A BUYING MESSAGE" in sys
    assert _GOAL_PHRASE not in sys


def test_a_buying_message_prompt_keeps_the_sales_goal_and_no_social_rule():
    seen = {}

    async def llm(system, user):
        seen["system"] = system
        return {"reply": "The cream is N5,000.", "cited": [], "confidence": 95, "unanswered": []}

    run(agent.draft_reply("how much is the cream", [], [], "dm", "instagram", "Shop", llm, intent="purchase"))
    assert _GOAL_PHRASE in seen["system"]
    assert "NOT A BUYING MESSAGE" not in seen["system"]
