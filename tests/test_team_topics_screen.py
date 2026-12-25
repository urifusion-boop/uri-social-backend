"""The chat screen's view of the hand-over (Part 4, 25 Dec 2026): what the team has in this chat, marking one
thing done, and whether Jane or a person is talking right now."""
import asyncio
from datetime import timedelta

import pytest
from fastapi import HTTPException

from app.agents.inbox import agent, router, team_topics as tt
from app.agents.inbox.entities import CONVERSATIONS, now

from tests.test_inbox_handover import NOTE, WS, _llm, world  # noqa: F401  (the fixture)

CTX = {"brand_id": WS, "user_id": "u1"}


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)



def test_the_chat_shows_what_the_team_has_and_one_can_be_marked_done(world):
    world.run(world.says("Yes"), _llm())
    view = router._agent_view(world.conv())
    thread = _run(router.list_messages(str(world.id), world.db, CTX))
    assert thread["talking"]["by"] in ("jane", "off", "person") and thread["messages"]
    assert [t["title"] for t in view["team_topics"]] == [NOTE["title"]]
    tid = view["team_topics"][0]["id"]
    out = _run(router.mark_team_topic_done(str(world.id), tid, world.db, CTX))
    assert out["team_topics"] == []
    conv = world.conv()
    assert conv["needs_human"] is False and conv["handover"] is None and tt.active(conv) == []
    with pytest.raises(HTTPException):                 # twice, or someone else's chat: nothing to do
        _run(router.mark_team_topic_done(str(world.id), tid, world.db, CTX))
    with pytest.raises(HTTPException):
        _run(router.mark_team_topic_done(str(world.id), tid, world.db, {"brand_id": "other"}))


def test_marking_one_done_keeps_the_chat_with_the_team_while_another_is_open():
    rows = tt.noted({}, title="Refund", summary="", reason="", new=True)
    rows = tt.noted({tt.FIELD: rows}, title="Bulk price", summary="", reason="", new=True)
    left = tt.mark_done({tt.FIELD: rows}, rows[0]["id"])
    assert [t["title"] for t in tt.shown({tt.FIELD: left})] == ["Bulk price"]
    assert tt.mark_done({tt.FIELD: left}, "nope") is None


def test_who_is_talking_follows_the_same_rules_as_the_reply():
    at = now()
    s = agent.normalize_settings({"auto_reply_enabled": True, "step_back_minutes": 30,
                                  "business_hours": {"enabled": False}})
    conv = {"kind": "dm", "platform": "whatsapp"}
    person = {"direction": "outbound", "actor_id": "u1", "text": "I'm on it", "received_at": at - timedelta(minutes=10)}
    customer = {"direction": "inbound", "actor_id": "", "text": "hi", "received_at": at - timedelta(minutes=11)}
    talking = agent.who_is_talking(s, conv, [customer, person], at)
    assert talking["by"] == "person" and abs((talking["until"] - (at + timedelta(minutes=20))).total_seconds()) < 2
    old = {**person, "received_at": at - timedelta(minutes=45)}
    assert agent.who_is_talking(s, conv, [customer, old], at)["by"] in ("jane", "off")
    assert agent.who_is_talking(s, {**conv, "assignee_id": "u2"}, [customer], at)["by"] == "person"
    off = agent.who_is_talking({**s, "auto_reply_enabled": False}, conv, [customer], at)
    assert off == {"by": "off", "until": None, "why": "Auto-replies are off"}
