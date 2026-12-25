"""Mixed messages (Part 3 of the smarter hand-over, 25 Dec 2026): a refund ask or a request for a person used to
hold the whole message, so "I want a refund, and do you have it in black?" got only "someone will get back to you".
Now that part goes to the team and Jane answers the rest. The model reads it; words only fill in what it missed."""
from app.agents.inbox import agent, situation as sit, team_topics as tt

from tests.test_inbox_handover import NOTE, _llm, world  # noqa: F401  (the fixture)
from tests.test_team_topics import ANSWER
from tests.test_inbox_agent import OPEN_HOURS, _conv, _settings

BASE = {"intent": "support", "urgency": "normal", "sentiment": "negative", "language": "en", "confidence": 90,
        "rationale": "", "emotion": "calm"}
REPLY = "Sorry about the bag. I've passed your refund to the team and they'll reply here. Yes, we have it in black for ₦12,000."


def _cls(data, text):
    return agent.coerce_classification({**BASE, **data}, text)


def test_a_refund_plus_a_question_is_split():
    cls = _cls({"exclusions": ["refund"], "for_team": "refund for the torn bag", "also_asks": True},
               "I want a refund for the torn bag. Do you have it in black?")
    assert agent.split_for_team(cls) == "refund for the torn bag"


def test_a_message_that_is_only_the_refund_is_not_split():
    cls = _cls({"exclusions": ["refund"], "for_team": "refund", "also_asks": False}, "I want a refund now")
    assert agent.split_for_team(cls) == ""


def test_words_the_model_missed_still_reach_the_team_but_do_not_hold_the_rest():
    cls = _cls({"exclusions": [], "for_team": "", "also_asks": True}, "I want my money back. What time do you close?")
    assert "refund" in cls["exclusions"] and agent.split_for_team(cls) == "What they said about refunds"


def test_asking_for_a_person_in_a_mixed_message_sends_only_that_part_to_the_team():
    async def llm(system, user):
        return {**BASE, "intent": "product_question", "exclusions": [], "wants_human": False, "also_asks": True}
    import asyncio
    cls = asyncio.get_event_loop().run_until_complete(
        agent.classify("Can I speak to the manager? Also what's the price of the black bag?", [], llm))
    assert cls["wants_human"] is True and agent.split_for_team(cls) == "Asked to speak to a person"


def test_a_split_message_is_sent_and_only_that_part_waits():
    cls = _cls({"exclusions": ["refund"], "for_team": "refund for the torn bag", "also_asks": True}, "x")
    draft = {"text": REPLY, "action": "answer", "sources": [], "unanswered": False, "confidence": 95,
             "foreign_contacts": [], "voice_handoff": ""}
    settings = _settings()

    def decide(c, d):
        return agent.decide_auto_reply(settings, _conv(), c, d, 0, False, OPEN_HOURS)
    assert decide(cls, draft)[0] is True
    whole = {**cls, "also_asks": False}
    send, why = decide(whole, draft)
    assert send is False and "Refunds" in why
    # A person asked for in a mixed message: the rest is answered, the request still reaches the team.
    asked = {**cls, "exclusions": [], "wants_human": True, "for_team": "wants the manager"}
    assert decide(asked, {**draft, "voice_handoff": sit.ASKED_FOR_PERSON})[0] is True
    # A brand rule that sends angry customers to a person still holds the whole message.
    assert decide(cls, {**draft, "voice_handoff": "Angry customer"})[0] is False


def test_jane_answers_the_rest_and_the_team_gets_the_refund(world):
    seen = {}
    out = world.run(world.says("I want a refund for the torn bag. Do you have it in black?"), _llm(
        {"intent": "support", "exclusions": ["refund"], "for_team": "refund for the torn bag", "also_asks": True},
        {**ANSWER, "reply": REPLY}, seen=seen))
    assert out["status"] == "auto_sent" and world.sent == [REPLY]
    system, user = seen["draft"][0]
    assert "for_the_team" in system and "refund for the torn bag" in user
    conv = world.conv()
    assert conv["needs_human"] is True and conv["handoff_reason"].startswith(agent.SPLIT_REASON)
    assert tt.active(conv) and world.alerts                       # a person is told, by email too
