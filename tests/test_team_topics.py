"""What the team has in a chat stays known after the team replies (Part 1 of the smarter hand-over,
25 Dec 2026): a reply from a person used to wipe it, so Jane forgot what the customer had been told."""
import asyncio
from datetime import timedelta

from app.agents.inbox import agent, handover, team_topics as tt
from app.agents.inbox.entities import now

from tests.test_inbox_handover import NOTE, WS, _llm, world  # noqa: F401  (the fixture)


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def test_a_hand_over_opens_a_topic_and_more_on_it_updates_the_same_one():
    rows = tt.noted({}, title="Ada's bag handle broke", summary="Handle broke on day one.", reason="Complaint", new=True)
    assert len(rows) == 1 and rows[0]["status"] == tt.WITH_TEAM
    rows = tt.noted({tt.FIELD: rows}, title="", summary="Handle broke; she sent a photo.", reason="", new=False)
    assert len(rows) == 1 and rows[0]["summary"] == "Handle broke; she sent a photo."
    rows = tt.noted({tt.FIELD: rows}, title="Ada wants a bulk price", summary="20 bags for an event.", reason="", new=True)
    assert [t["title"] for t in rows] == ["Ada's bag handle broke", "Ada wants a bulk price"]


def test_what_the_team_said_is_kept_on_the_newest_open_topic():
    rows = tt.noted({}, title="Refund for the broken bag", summary="Wants her money back.", reason="", new=True)
    rows = tt.team_replied({tt.FIELD: rows}, "We'll send a new one on Monday.")
    assert rows[0]["status"] == tt.TEAM_REPLIED and rows[0]["team_said"][0]["text"] == "We'll send a new one on Monday."
    text = tt.for_jane({tt.FIELD: rows})
    assert "Refund for the broken bag" in text and "We'll send a new one on Monday." in text


def test_the_customer_coming_back_to_a_topic_puts_it_with_the_team_again():
    rows = tt.noted({}, title="Bag", summary="Broken.", reason="", new=True)
    rows = tt.team_replied({tt.FIELD: rows}, "Checking.")
    rows = tt.noted({tt.FIELD: rows}, title="", summary="Still broken, any news?", reason="", new=False)
    assert rows[0]["status"] == tt.WITH_TEAM and rows[0]["team_said"]


def test_a_settled_chat_and_an_old_topic_are_no_longer_with_the_team():
    rows = tt.noted({}, title="Bag", summary="Broken.", reason="", new=True)
    assert tt.active({tt.FIELD: tt.all_done({tt.FIELD: rows})}) == []
    old = [{**rows[0], "last_at": now() - tt.STALE_AFTER - timedelta(hours=1)}]
    assert tt.active({tt.FIELD: old}) == [] and tt.for_jane({tt.FIELD: old}) == ""
    assert tt.team_replied({tt.FIELD: old}, "hi") == old                # nothing open: nothing to attach to


def test_topics_are_capped_dropping_settled_ones_first():
    rows = []
    for i in range(tt.KEEP + 3):
        rows = tt.noted({tt.FIELD: rows}, title=f"T{i}", summary="", reason="", new=True)
        if i == 0:
            rows = tt.all_done({tt.FIELD: rows})
    assert len(rows) == tt.KEEP and "T0" not in [t["title"] for t in rows]


def test_a_team_reply_keeps_the_topic_and_jane_hears_what_was_said(world):
    world.run(world.says("Yes"), _llm())
    assert world.conv()[tt.FIELD][0]["title"] == NOTE["title"]
    _run(agent.record_outcome(world.db, WS, str(world.id), "", "I've sent you the payment details, Tolu."))
    conv = world.conv()
    assert not handover.open_handover(conv)                             # the wait is answered...
    topic = conv[tt.FIELD][0]                                           # ...but the topic is still known
    assert topic["status"] == tt.TEAM_REPLIED and "payment details" in topic["team_said"][0]["text"]
    seen = {}
    _run(world.db["conversations"].update_one({"_id": world.id}, {"$set": {"agent_resumed_at": now()}}))
    world.run(world.says("Do you also sell the Max plan?"), _llm({"intent": "question"}, {
        "reply": "We do.", "action": "answer", "confidence": 95}, seen=seen))
    prompt = seen["draft"][0][1]
    assert "I've sent you the payment details, Tolu." in prompt and NOTE["title"] in prompt


def test_the_hand_over_writer_sees_what_the_team_already_has():
    seen = []

    async def llm(system, user):
        seen.append(user)
        return {"customer_line": "We have that too.", "title": "Tolu again", "summary": "Same order.",
                "next_step": "Reply.", "new": False}
    out = _run(handover.compose(llm, name="Tolu", text="any news?", raw_text="", attachments=None, history=[],
                                notes="", reason="", business="Shop", team_has="- Tolu wants the Pro Plan: waiting."))
    assert "team_already_has" in seen[0] and out["new"] is False
    out = _run(handover.compose(None, name="Tolu", text="any news?", raw_text="", attachments=None, history=[],
                                notes="", reason="", business="Shop", team_has="- something"))
    assert out["new"] is False                                         # no model: not a new topic either
