"""Disconnecting a WhatsApp number and connecting it again must leave its chats answerable.

On prod (10 Dec 2026) a number was reconnected, a customer wrote in an existing chat, and the
reply failed: the chat still pointed at the connection record the disconnect had deleted."""
import asyncio
from datetime import datetime, timezone

import pytest
from bson import ObjectId
from fastapi import HTTPException

from app.agents.inbox import router
from app.agents.inbox.accounts import account_for
from app.agents.inbox.channels import account_for_event, prune_stale_claims, release_channels
from app.agents.inbox.entities import CHANNEL_ACCOUNTS, CONVERSATIONS
from app.agents.inbox.ingest import record_event
from app.agents.inbox.send import send_reply

mongomock_motor = pytest.importorskip("mongomock_motor")
WS, CUSTOMER = "ws1", "2348011112222"


def run(coro):
    return asyncio.run(coro)


def new_db():
    return mongomock_motor.AsyncMongoMockClient()["wa"]


async def connect(db, number="PN1", ws=WS):
    return (await db[CHANNEL_ACCOUNTS].insert_one({
        "workspace_id": ws, "platform": "whatsapp", "external_account_id": number,
        "access_token": f"tok-{number}", "connected_at": datetime.now(timezone.utc)})).inserted_id


async def receive(db, mid, number="PN1"):
    """A customer message, filed the way the webhook files it."""
    acc = await account_for_event(db, number)
    ev = {"type": "dm", "external_account_id": number, "external_user_id": CUSTOMER,
          "external_thread_id": CUSTOMER, "display_name": "Ada", "provider_message_id": mid,
          "text": "Hello", "attachments": [], "provider_timestamp": datetime.now(timezone.utc)}
    assert await record_event(db, acc["workspace_id"], str(acc["_id"]), "whatsapp", ev)
    return await db[CONVERSATIONS].find_one({"workspace_id": acc["workspace_id"]})


def test_a_message_after_a_reconnect_makes_the_old_chat_answerable():
    async def go():
        db, used = new_db(), []
        await connect(db)
        before = await receive(db, "m1")
        # As on prod: deleted before threads kept their number.
        await db[CHANNEL_ACCOUNTS].delete_many({})
        await db[CONVERSATIONS].update_many({}, {"$unset": {"channel_external_id": ""}})
        new = await connect(db)
        conv = await receive(db, "m2")
        assert conv["_id"] == before["_id"] and conv["channel_account_id"] == str(new)

        async def transport(conv_, account, text):
            used.append(account["access_token"])
            return "wamid.out"
        out = await send_reply(db, WS, str(conv["_id"]), "Hi", idempotency_key="k", actor_id="u",
                               transport=transport, account=await account_for(db, conv) or {})
        assert out["delivery"] == "accepted" and used == ["tok-PN1"]
    run(go())


def test_a_chat_can_be_answered_after_a_reconnect_before_the_customer_writes_again():
    async def go():
        db = new_db()
        await connect(db)
        await receive(db, "m1")
        await db[CONVERSATIONS].update_many({}, {"$unset": {"channel_external_id": ""}})   # an older chat
        assert await release_channels(db, WS, platform="whatsapp") == 1
        new = await connect(db)
        conv = await db[CONVERSATIONS].find_one({})
        assert (await account_for(db, conv))["_id"] == new
        assert (await db[CONVERSATIONS].find_one({}))["channel_account_id"] == str(new)
        # Templates look the number up the same way.
        _, account = await router._whatsapp_conversation(db, WS, str(conv["_id"]))
        assert account["_id"] == new
    run(go())


def test_a_different_number_never_answers_the_chat():
    async def go():
        db = new_db()
        await connect(db)
        await receive(db, "m1")
        await release_channels(db, WS, platform="whatsapp")
        await connect(db, "PN2")
        conv = await db[CONVERSATIONS].find_one({})
        assert await account_for(db, conv) is None
        with pytest.raises(HTTPException) as e:
            await router._whatsapp_conversation(db, WS, str(conv["_id"]))
        assert e.value.status_code == 409
    run(go())


def test_the_same_number_in_another_workspace_never_answers_the_chat():
    async def go():
        db = new_db()
        await connect(db)
        await receive(db, "m1")
        await connect(db, ws="ws2")
        assert await prune_stale_claims(db, "ws2", "PN1") == 1
        conv = await db[CONVERSATIONS].find_one({"workspace_id": WS})
        assert conv["channel_external_id"] == "PN1" and await account_for(db, conv) is None
        back = await connect(db)      # the first workspace takes the number back
        assert (await account_for(db, conv))["_id"] == back
    run(go())


def test_a_customer_who_writes_to_a_second_number_is_answered_from_it():
    async def go():
        db = new_db()
        await connect(db)
        await receive(db, "m1")
        second = await connect(db, "PN2")
        conv = await receive(db, "m2", "PN2")
        assert (await account_for(db, conv))["_id"] == second
    run(go())


def test_a_chat_with_no_known_number_is_refused_not_guessed():
    async def go():
        db = new_db()
        await connect(db)
        assert await account_for(db, {"_id": ObjectId(), "workspace_id": WS, "platform": "whatsapp",
                                      "channel_account_id": str(ObjectId())}) is None
    run(go())
