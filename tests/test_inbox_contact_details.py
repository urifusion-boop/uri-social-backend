"""The chat list carries who the customer is: on WhatsApp their number, and when they first wrote."""
import asyncio
from datetime import datetime, timezone

from mongomock_motor import AsyncMongoMockClient

from app.agents.inbox.entities import CONVERSATIONS, IDENTITIES
from app.agents.inbox.router import list_conversations

WS = "brnd_contact_test"


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


async def _world():
    db = AsyncMongoMockClient()["t"]
    since = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    wa = await db[IDENTITIES].insert_one({"workspace_id": WS, "platform": "whatsapp", "external_user_id": "2349135175220",
                                          "display_name": "Uche", "first_seen_at": since})
    fb = await db[IDENTITIES].insert_one({"workspace_id": WS, "platform": "facebook", "external_user_id": "77001234",
                                          "display_name": "Ada", "first_seen_at": since})
    for ident, platform in ((wa.inserted_id, "whatsapp"), (fb.inserted_id, "facebook")):
        await db[CONVERSATIONS].insert_one({"workspace_id": WS, "platform": platform, "kind": "dm", "status": "open",
                                            "contact_identity_id": str(ident), "last_activity_at": since})
    return db


def test_a_whatsapp_chat_shows_the_number_and_a_messenger_chat_does_not_leak_its_id():
    async def go():
        db = await _world()
        out = await list_conversations(channel=None, status=None, assignee=None, limit=50, db=db,
                                       brand_ctx={"brand_id": WS})
        rows = {r["platform"]: r for r in out["conversations"]}
        assert rows["whatsapp"]["contact_phone"] == "2349135175220"
        assert rows["facebook"]["contact_phone"] == ""                 # a page-scoped id is not a phone number
        assert rows["whatsapp"]["contact_since"] and rows["facebook"]["contact_since"]
    run(go())
