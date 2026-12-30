"""A message that arrives while the business is closed is answered when it next opens, not left
for a person. after_hours.sweep finds the flagged chats whose business is now open and runs Jane."""
import asyncio
from datetime import datetime, timezone

from bson import ObjectId
from mongomock_motor import AsyncMongoMockClient

from app.agents.inbox import after_hours, agent
from app.agents.inbox.entities import CONVERSATIONS, MESSAGES, Direction

DAY = datetime(2026, 11, 18, 11, 0, tzinfo=timezone.utc)      # Wed 12:00 Lagos — inside 09:00–18:00
NIGHT = datetime(2026, 11, 18, 21, 0, tzinfo=timezone.utc)    # Wed 22:00 Lagos — closed


def run(c):
    return asyncio.run(c)


def on_settings(**over):
    s = agent.normalize_settings({})
    s["auto_reply_enabled"] = True
    s.update(over)
    return s


def use(monkeypatch, settings):
    async def fake_load(_db, _ws):
        return settings
    monkeypatch.setattr(agent, "load_settings", fake_load)


async def seed(db, awaiting=True, ws="b1"):
    conv = {"_id": ObjectId(), "workspace_id": ws, "platform": "whatsapp", "kind": "dm"}
    if awaiting:
        conv["awaiting_open"] = True
    await db[CONVERSATIONS].insert_one(conv)
    await db[MESSAGES].insert_one({"workspace_id": ws, "conversation_id": str(conv["_id"]),
                                   "direction": Direction.INBOUND.value, "text": "Do you have size 42?",
                                   "received_at": NIGHT})
    return conv


class Spy:
    def __init__(self):
        self.calls = []

    async def __call__(self, db, ws, cid, mid, transport=None):
        self.calls.append((ws, cid, mid))


def test_a_message_held_overnight_is_answered_when_the_business_opens(monkeypatch):
    db = AsyncMongoMockClient()["t"]
    use(monkeypatch, on_settings())
    conv = run(seed(db))
    spy = Spy()
    answered = run(after_hours.sweep(db, at=DAY, process=spy))
    assert answered == 1 and len(spy.calls) == 1
    assert spy.calls[0][1] == str(conv["_id"])
    fresh = run(db[CONVERSATIONS].find_one({"_id": conv["_id"]}))
    assert "awaiting_open" not in fresh, "the flag is cleared so it is never answered twice"


def test_it_waits_while_the_business_is_still_closed(monkeypatch):
    db = AsyncMongoMockClient()["t"]
    use(monkeypatch, on_settings())
    conv = run(seed(db))
    spy = Spy()
    assert run(after_hours.sweep(db, at=NIGHT, process=spy)) == 0 and not spy.calls
    fresh = run(db[CONVERSATIONS].find_one({"_id": conv["_id"]}))
    assert fresh.get("awaiting_open") is True, "still flagged, to catch up when it does open"


def test_it_leaves_the_chat_alone_when_auto_replies_are_off(monkeypatch):
    db = AsyncMongoMockClient()["t"]
    use(monkeypatch, on_settings(auto_reply_enabled=False))
    run(seed(db))
    spy = Spy()
    assert run(after_hours.sweep(db, at=DAY, process=spy)) == 0 and not spy.calls


def test_a_second_sweep_does_not_answer_the_same_chat_again(monkeypatch):
    db = AsyncMongoMockClient()["t"]
    use(monkeypatch, on_settings())
    run(seed(db))
    spy = Spy()
    assert run(after_hours.sweep(db, at=DAY, process=spy)) == 1
    assert run(after_hours.sweep(db, at=DAY, process=spy)) == 0, "the flag is gone after the first run"


def test_only_flagged_chats_are_swept(monkeypatch):
    db = AsyncMongoMockClient()["t"]
    use(monkeypatch, on_settings())
    run(seed(db, awaiting=False))      # an ordinary chat, never held for hours
    spy = Spy()
    assert run(after_hours.sweep(db, at=DAY, process=spy)) == 0 and not spy.calls
