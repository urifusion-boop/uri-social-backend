"""What the team has in a chat stays known after the team replies (Part 1 of the smarter hand-over,
25 Dec 2026): a reply from a person used to wipe it, so Jane forgot what the customer had been told."""
import asyncio
from datetime import timedelta

from app.agents.inbox import agent, handover, team_topics as tt
from app.agents.inbox.entities import CONVERSATIONS, MESSAGES, now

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
    _run(world.db[CONVERSATIONS].update_one({"_id": world.id}, {"$set": {"agent_resumed_at": now()}}))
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


# ── Part 2: stepping back only while a person is in the chat, and picking up ──

ANSWER = {"reply": "We open at 9.", "action": "answer", "confidence": 95}


def test_jane_stays_out_while_a_person_is_chatting_and_picks_up_after(world):
    world.says("Let me check that for you", direction="outbound", actor="u1", ago=10 * 60)
    out = world.run(world.says("What time do you open?"), _llm({"intent": "question"}, ANSWER))
    assert out["status"] != "auto_sent" and world.sent == []
    _run(world.db[MESSAGES].update_many({"actor_id": "u1"}, {"$set": {"received_at": now() - timedelta(minutes=45)}}))
    out = world.run(world.says("Hello? What time do you open?"), _llm({"intent": "question"}, ANSWER))
    assert out["status"] == "auto_sent" and world.sent == ["We open at 9."]


def test_the_team_saying_jane_will_continue_gives_her_the_chat_at_once(world):
    world.says("All sorted. Jane will help you from here.", direction="outbound", actor="u1", ago=60)
    seen = {}
    out = world.run(world.says("Great, what time do you open?"),
                    _llm({"intent": "question", "team_passed_back": True}, ANSWER, seen=seen))
    assert out["status"] == "auto_sent" and world.sent == ["We open at 9."]
    assert world.conv()["agent_resumed_by"] == "team_message"
    assert "Jane will help you from here." in seen["label"][0][1]          # the check saw what the person wrote


def test_without_a_person_in_the_chat_there_is_nothing_to_pass_back(world):
    out = world.run(world.says("Hi"), _llm({"intent": "engagement", "team_passed_back": True, "team_settled": True},
                                           {"reply": "Hi!", "action": "answer", "confidence": 95}))
    assert out["status"] == "auto_sent" and not world.conv().get("agent_resumed_at")


def test_a_topic_the_team_settled_is_done_and_jane_remembers_what_they_said(world):
    world.run(world.says("Yes"), _llm())
    _run(agent.record_outcome(world.db, WS, str(world.id), "", "Payment received, your Pro Plan is active."))
    _run(world.db[MESSAGES].insert_one({"workspace_id": WS, "conversation_id": str(world.id), "direction": "outbound",
                                          "text": "Payment received, your Pro Plan is active.", "actor_id": "u1",
                                          "received_at": now() - timedelta(minutes=45)}))
    seen = {}
    world.run(world.says("Thanks! Also, do you have a yearly plan?"),
              _llm({"intent": "question", "team_settled": True}, ANSWER, seen=seen))
    conv = world.conv()
    assert tt.active(conv) == [] and conv[tt.FIELD][0]["status"] == tt.DONE and conv["needs_human"] is False
    assert "Settled by the team" in tt.for_jane(conv) and "Pro Plan is active" in tt.for_jane(conv)


def test_asking_again_about_what_the_team_has_is_answered_and_the_team_hears_it(world):
    world.run(world.says("Yes"), _llm())
    _run(agent.record_outcome(world.db, WS, str(world.id), "", "I'll send the details shortly."))
    bells = len(world.bell)
    out = world.run(world.says("Any news on my order?"), _llm({"intent": "support"}, {
        **ANSWER, "reply": "The team has your order and will reply right here.", "team_topic": NOTE["title"]}))
    assert out["status"] == "auto_sent" and world.sent[-1] == "The team has your order and will reply right here."
    conv = world.conv()
    assert conv["needs_human"] is True and tt.active(conv)[-1]["status"] == tt.WITH_TEAM
    assert len(world.bell) == bells + 1 and "asked again" in world.bell[-1]["title"]
