"""Connecting WhatsApp to Onebox without copying IDs: plain errors, a status a business
owner understands, the first customer message confirmed, and URI's own numbers protected."""
import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.agents.inbox import whatsapp
from app.agents.inbox.entities import CHANNEL_ACCOUNTS, CONVERSATIONS, MESSAGES

mongomock_motor = pytest.importorskip("mongomock_motor")


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _client(responses):
    client = MagicMock()
    client.request = AsyncMock(side_effect=[MagicMock(json=MagicMock(return_value=r)) for r in responses])
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm, client


@pytest.mark.parametrize("meta, expect", [
    ("This authorization code has been used.", "sign-in has expired"),
    ("Phone number is already registered with another BSP", "already connected to another WhatsApp service"),
    ("Two step verification PIN Mismatch", "two-step verification PIN"),
    ("Business verification is required", "verified"),
    ("(#200) Requires permission", "wasn't given access"),
])
def test_meta_errors_become_plain_instructions(meta, expect):
    assert expect in whatsapp.friendly_error(meta)


def test_unknown_errors_still_say_what_meta_said():
    msg = whatsapp.friendly_error("Something odd happened")
    assert "Something odd happened" in msg and "try again" in msg


def test_status_lines_are_plain_words():
    lines = whatsapp.describe_number({"verified_name": "Macariusville", "name_status": "PENDING_REVIEW",
                                      "quality_rating": "GREEN", "messaging_limit_tier": "TIER_1K"})
    text = " ".join(l["text"] for l in lines)
    assert "still reviewing the business name \"Macariusville\"" in text
    assert "quality is good" in text and "1,000 new customers a day" in text
    assert [l["level"] for l in lines] == ["warn", "ok", "ok"]
    bad = whatsapp.describe_number({"quality_rating": "RED", "status": "FLAGGED"})
    assert all(l["level"] == "bad" for l in bad)


async def _seed(db, with_message: bool):
    acc = await db[CHANNEL_ACCOUNTS].insert_one({
        "workspace_id": "ws1", "platform": "whatsapp", "external_account_id": "PN1", "access_token": "T",
        "name": "URI", "display_phone_number": "+234 800", "coexistence": True})
    conv = await db[CONVERSATIONS].insert_one({"workspace_id": "ws1", "channel_account_id": str(acc.inserted_id)})
    if with_message:
        await db[MESSAGES].insert_one({"workspace_id": "ws1", "conversation_id": str(conv.inserted_id),
                                       "direction": "inbound", "received_at": datetime(2026, 12, 8, 10, 0)})


def test_status_reports_meta_info_and_the_first_customer_message():
    db = mongomock_motor.AsyncMongoMockClient()["wa"]
    run(_seed(db, with_message=True))
    cm, _ = _client([{"display_phone_number": "+234 800 000 0000", "verified_name": "Macariusville",
                      "name_status": "APPROVED", "quality_rating": "GREEN"}])
    with patch("app.agents.inbox.whatsapp.httpx.AsyncClient", return_value=cm):
        [n] = run(whatsapp.number_status(db, "ws1"))
    assert n["name"] == "Macariusville" and n["coexistence"] is True and not n["needs_reconnect"]
    assert n["last_customer_message_at"] == datetime(2026, 12, 8, 10, 0)
    assert n["status"][0]["text"].startswith("Business name \"Macariusville\" is approved")


def test_unknown_fields_fall_back_and_a_dead_token_asks_for_reconnect():
    db = mongomock_motor.AsyncMongoMockClient()["wa"]
    run(_seed(db, with_message=False))
    cm, client = _client([{"error": {"message": "(#100) Tried accessing nonexisting field (messaging_limit_tier)"}},
                          {"display_phone_number": "+234 800", "verified_name": "URI", "quality_rating": "GREEN"}])
    with patch("app.agents.inbox.whatsapp.httpx.AsyncClient", return_value=cm):
        [n] = run(whatsapp.number_status(db, "ws1"))
    assert client.request.call_count == 2 and not n["needs_reconnect"] and n["last_customer_message_at"] is None

    cm, _ = _client([{"error": {"message": "Error validating access token"}}] * 2)
    with patch("app.agents.inbox.whatsapp.httpx.AsyncClient", return_value=cm):
        [n] = run(whatsapp.number_status(db, "ws1"))
    assert n["needs_reconnect"] and "reconnect" in n["status"][0]["text"]


def test_customers_cannot_connect_by_id_with_uris_own_token():
    from app.agents.inbox import router
    db = mongomock_motor.AsyncMongoMockClient()["wa"]
    run(db["users"].insert_one({"userId": "u1", "email": "customer@example.com"}))
    with patch("app.routers.admin_router._is_admin_email", new=AsyncMock(return_value=False)), \
         patch.object(whatsapp, "connect", new=AsyncMock()) as connect:
        with pytest.raises(HTTPException) as e:
            run(router.whatsapp_connect({"waba_id": "1", "phone_number_id": "2"}, db=db,
                                        brand_ctx={"brand_id": "ws1", "user_id": "u1"}))
    assert e.value.status_code == 403
    connect.assert_not_called()


def test_admins_can_still_connect_uris_numbers_by_id():
    from app.agents.inbox import router
    db = mongomock_motor.AsyncMongoMockClient()["wa"]
    run(db["users"].insert_one({"userId": "a1", "email": "admin@uri.com"}))
    with patch("app.routers.admin_router._is_admin_email", new=AsyncMock(return_value=True)), \
         patch.object(router.settings, "WHATSAPP_SYSTEM_TOKEN", "SYS"), \
         patch.object(whatsapp, "connect", new=AsyncMock(return_value={"name": "URI"})) as connect:
        out = run(router.whatsapp_connect({"waba_id": "1", "phone_number_id": "2"}, db=db,
                                          brand_ctx={"brand_id": "ws1", "user_id": "a1"}))
    assert out == {"connected": {"name": "URI"}} and connect.await_args.kwargs["token"] == "SYS"


def test_a_failed_connect_returns_plain_words():
    from app.agents.inbox import router
    db = mongomock_motor.AsyncMongoMockClient()["wa"]
    with patch.object(whatsapp, "exchange_code", new=AsyncMock(return_value="T")), \
         patch.object(whatsapp, "connect", new=AsyncMock(
             side_effect=whatsapp.WhatsAppConnectError("Two step verification PIN Mismatch"))):
        with pytest.raises(HTTPException) as e:
            run(router.whatsapp_connect({"code": "c", "waba_id": "1", "phone_number_id": "2"}, db=db,
                                        brand_ctx={"brand_id": "ws1", "user_id": "u1"}))
    assert e.value.status_code == 502 and "two-step verification PIN" in e.value.detail
