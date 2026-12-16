"""WhatsApp in the unified inbox: webhook parsing, delivery statuses, connecting a
number and sending, against a fake Meta."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.inbox import whatsapp
from app.agents.inbox.entities import CHANNEL_ACCOUNTS, MESSAGES
from app.agents.inbox.ingest import parse_meta_event

mongomock_motor = pytest.importorskip("mongomock_motor")


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def hook(messages=None, statuses=None, contacts=None):
    return {"object": "whatsapp_business_account", "entry": [{"id": "WABA1", "changes": [{
        "field": "messages", "value": {
            "messaging_product": "whatsapp",
            "metadata": {"display_phone_number": "2348166462270", "phone_number_id": "PN1"},
            "contacts": contacts or [{"wa_id": "2348011112222", "profile": {"name": "Ada"}}],
            "messages": messages or [], "statuses": statuses or []}}]}]}


def test_a_text_message_becomes_an_inbox_dm():
    ev = parse_meta_event(hook([{"from": "2348011112222", "id": "wamid.1", "timestamp": "1760000000",
                                 "type": "text", "text": {"body": "Do you deliver to Ikeja?"}}]))
    assert len(ev) == 1
    e = ev[0]
    assert (e["type"], e["external_account_id"], e["external_thread_id"]) == ("dm", "PN1", "2348011112222")
    assert e["display_name"] == "Ada" and e["text"] == "Do you deliver to Ikeja?"
    assert e["provider_message_id"] == "wamid.1" and e["provider_timestamp"].year == 2025


def test_media_shows_a_label_and_keeps_the_caption():
    ev = parse_meta_event(hook([{"from": "2348011112222", "id": "wamid.2", "timestamp": "1760000000",
                                 "type": "image", "image": {"id": "MEDIA1", "mime_type": "image/jpeg",
                                                            "caption": "this one"}}]))
    assert ev[0]["text"] == "[Photo] this one"
    assert ev[0]["attachments"] == [{"type": "image", "media_id": "MEDIA1", "mime_type": "image/jpeg"}]


def test_no_profile_name_falls_back_to_the_number_and_ads_are_credited():
    ev = parse_meta_event(hook(
        [{"from": "2348033334444", "id": "wamid.3", "timestamp": "1760000000", "type": "text",
          "text": {"body": "hi"}, "referral": {"source_type": "ad", "source_id": "AD9"}}], contacts=[]))
    assert ev[0]["display_name"] == "+2348033334444" and ev[0]["source_ad_id"] == "AD9"


def test_statuses_are_not_messages_but_update_delivery():
    payload = hook(statuses=[{"id": "wamid.out", "status": "failed", "timestamp": "1760000000",
                              "errors": [{"title": "Re-engagement message"}]}])
    assert parse_meta_event(payload) == []
    db = mongomock_motor.AsyncMongoMockClient()["wa"]
    run(db[MESSAGES].insert_one({"provider_message_id": "wamid.out", "direction": "outbound"}))
    assert run(whatsapp.apply_statuses(db, payload)) == 1
    msg = run(db[MESSAGES].find_one({"provider_message_id": "wamid.out"}))
    assert msg["provider_status"] == "failed" and msg["failure_reason"] == "Re-engagement message"


def _client(responses):
    client = MagicMock()
    client.request = AsyncMock(side_effect=[MagicMock(json=MagicMock(return_value=r)) for r in responses])
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm, client


def test_connecting_subscribes_registers_and_stores_the_channel():
    db = mongomock_motor.AsyncMongoMockClient()["wa"]
    cm, client = _client([{"success": True},
                          {"display_phone_number": "+234 816 646 2270", "verified_name": "URI", "quality_rating": "GREEN"},
                          {"success": True}])
    with patch("app.agents.inbox.whatsapp.httpx.AsyncClient", return_value=cm), \
         patch("app.agents.inbox.channels.prune_stale_claims", new=AsyncMock(return_value=0)):
        out = run(whatsapp.connect(db, "ws1", token="T", waba_id="WABA1", phone_number_id="PN1"))
    calls = [(c.args[0], c.args[1].rsplit("/", 2)[-2:]) for c in client.request.call_args_list]
    assert calls[0] == ("POST", ["WABA1", "subscribed_apps"]) and calls[2] == ("POST", ["PN1", "register"])
    row = run(db[CHANNEL_ACCOUNTS].find_one({"external_account_id": "PN1"}))
    assert row["platform"] == "whatsapp" and row["workspace_id"] == "ws1" and row["waba_id"] == "WABA1"
    assert out["display_phone_number"] == "+234 816 646 2270"


def test_coexistence_numbers_are_not_re_registered():
    db = mongomock_motor.AsyncMongoMockClient()["wa"]
    cm, client = _client([{"success": True}, {"display_phone_number": "+1", "verified_name": "X"}])
    with patch("app.agents.inbox.whatsapp.httpx.AsyncClient", return_value=cm), \
         patch("app.agents.inbox.channels.prune_stale_claims", new=AsyncMock(return_value=0)):
        run(whatsapp.connect(db, "ws1", token="T", waba_id="W", phone_number_id="P", coexistence=True))
    assert client.request.call_count == 2


def test_inbox_replies_on_a_whatsapp_thread_go_through_the_cloud_api():
    from app.agents.inbox.meta_transport import meta_transport
    with patch("app.agents.inbox.whatsapp.send_text", new=AsyncMock(return_value="wamid.sent")) as send:
        mid = run(meta_transport({"platform": "whatsapp", "kind": "dm", "external_thread_id": "2348011112222"},
                                 {"external_account_id": "PN1", "access_token": "T"}, "Yes, we do!"))
    assert mid == "wamid.sent"
    send.assert_awaited_once()
    assert send.await_args.args[1:] == ("2348011112222", "Yes, we do!")


def test_a_closed_window_says_to_use_a_template():
    resp = MagicMock(status_code=400, content=b"x",
                     json=MagicMock(return_value={"error": {"code": 131047, "message": "Re-engagement"}}))
    client = MagicMock(post=AsyncMock(return_value=resp))
    cm = MagicMock(__aenter__=AsyncMock(return_value=client), __aexit__=AsyncMock(return_value=False))
    with patch("app.agents.inbox.whatsapp.httpx.AsyncClient", return_value=cm):
        with pytest.raises(Exception, match="template"):
            run(whatsapp.send_text({"external_account_id": "PN1", "access_token": "T"}, "234", "hi"))


# ── What WhatsApp doesn't pass on, edits and deletions (16 Dec) ──────────────

def _msg(mid, kind, **extra):
    return {"from": "2348011112222", "id": mid, "timestamp": "1760000000", "type": kind, **extra}


def test_an_unsupported_message_says_what_it_was_and_where_to_see_it():
    ev = parse_meta_event(hook([_msg("wamid.u1", "unsupported", unsupported={"type": "video_note"},
                                     errors=[{"code": 131051, "title": "Message type unknown"}])]))[0]
    assert ev["text"] == "[Sent a round video note that WhatsApp only shows on the phone. Open WhatsApp on your phone to see it.]"
    assert ev["no_reply"] == "unsupported"


def test_an_unsupported_message_with_no_kind_still_reads_plainly():
    ev = parse_meta_event(hook([_msg("wamid.u2", "unsupported", errors=[
        {"code": 131051, "details": "Message type is currently not supported."}])]))[0]
    assert "[unsupported]" not in ev["text"] and "view-once photo" in ev["text"] and "Open WhatsApp" in ev["text"]


@pytest.mark.parametrize("hint,label", [("view_once", "view-once"), ("poll_creation", "a poll"), ("event", "an event")])
def test_the_kind_comes_from_whatever_whatsapp_says(hint, label):
    ev = parse_meta_event(hook([_msg("wamid.k", "unsupported", unsupported={"type": hint})]))[0]
    assert label in ev["text"]


def test_messages_saved_before_this_read_the_same_way():
    assert whatsapp.shown_text("[unsupported]").startswith("[Sent something")
    assert "Edited an earlier message" in whatsapp.shown_text("[edit]")
    assert whatsapp.shown_text("hello") == "hello"


def _db():
    return mongomock_motor.AsyncMongoMockClient()["t"]


def _store(db, ev):
    from app.agents.inbox.ingest import record_event
    return run(record_event(db, "ws1", "acct1", "whatsapp", ev))


def test_an_edit_changes_the_original_message_instead_of_arriving_as_edit():
    db = _db()
    first = parse_meta_event(hook([_msg("wamid.e1", "text", text={"body": "I want 2 trays"})]))[0]
    assert _store(db, first)
    edit = parse_meta_event(hook([_msg("wamid.e2", "edit", edit={
        "original_message_id": "wamid.e1", "message": {"type": "text", "text": {"body": "I want 3 trays"}}})]))[0]
    assert edit["edit_of"] == "wamid.e1" and edit["text"] == "I want 3 trays"
    assert _store(db, edit) is None                      # no new message, so nothing for Jane
    rows = run(db[MESSAGES].find({}).to_list(10))
    assert len(rows) == 1 and rows[0]["text"] == "I want 3 trays"
    assert rows[0]["edited"] is True and rows[0]["original_text"] == "I want 2 trays"


def test_a_deleted_message_is_marked_deleted():
    db = _db()
    _store(db, parse_meta_event(hook([_msg("wamid.d1", "text", text={"body": "oops"})]))[0])
    gone = parse_meta_event(hook([_msg("wamid.d2", "revoke", revoke={"original_message_id": "wamid.d1"})]))[0]
    assert _store(db, gone) is None
    row = run(db[MESSAGES].find_one({}))
    assert row["text"] == "[Message deleted]" and row["deleted"] is True


def test_an_edit_of_a_message_uri_never_had_arrives_as_a_normal_message():
    db = _db()
    edit = parse_meta_event(hook([_msg("wamid.e9", "edit", edit={
        "original_message_id": "wamid.before", "message": {"type": "text", "text": {"body": "Is it still available?"}}})]))[0]
    assert _store(db, edit)
    assert run(db[MESSAGES].find_one({}))["text"] == "Is it still available?"


def test_jane_neither_answers_nor_judges_a_message_she_cannot_read():
    from app.agents.inbox import agent
    db = _db()
    mid = _store(db, parse_meta_event(hook([_msg("wamid.u3", "unsupported")]))[0])
    conv = run(db["inbox_conversations"].find_one({})) or run(db[MESSAGES].find_one({}))

    async def never(system, user):
        raise AssertionError("Jane must not read this")
    out = run(agent.process_inbound(db, "ws1", conv.get("conversation_id") or str(conv["_id"]), mid, never))
    assert out["status"] == "nothing_to_read"
    assert run(db[MESSAGES].find_one({}))["reply_state"] == "done"
