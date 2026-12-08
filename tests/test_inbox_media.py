"""Customer photos and files in Onebox: kept before Meta's links expire, shown through
short-lived links, and photos described so Jane knows what the customer sent."""
import asyncio
import io
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bson import ObjectId

from app.agents.inbox import media, whatsapp
from app.agents.inbox.entities import MESSAGES

mongomock_motor = pytest.importorskip("mongomock_motor")

WS = "brnd_personal_u1"


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _png() -> bytes:
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (40, 30), (200, 10, 10)).save(out, "PNG")
    return out.getvalue()


async def _db(attachments, text=""):
    db = mongomock_motor.AsyncMongoMockClient()["t"]
    res = await db[MESSAGES].insert_one({"workspace_id": WS, "conversation_id": "c1", "direction": "inbound",
                                         "text": text, "attachments": attachments, "received_at": 1})
    return db, str(res.inserted_id)


def _client(get_json=None):
    client = MagicMock()
    client.get = AsyncMock(return_value=MagicMock(json=MagicMock(return_value=get_json or {})))
    cm = MagicMock(__aenter__=AsyncMock(return_value=client), __aexit__=AsyncMock(return_value=False))
    return cm, client


def _store(db, msg_id, account, download, get_json=None, describe="A red leather handbag with a gold clasp."):
    cm, client = _client(get_json)
    put = AsyncMock()
    with patch.dict("os.environ", {"S3_MEDIA_BUCKET": "bucket"}), \
            patch.object(media.httpx, "AsyncClient", return_value=cm), \
            patch.object(media, "_download", download), patch.object(media, "_put", put), \
            patch.object(media, "describe_photo", AsyncMock(return_value=describe)):
        n = run(media.store_attachments(db, account, msg_id))
    msg = run(db[MESSAGES].find_one({"_id": ObjectId(msg_id)}))
    return n, msg["attachments"], put, client


WA = {"platform": "whatsapp", "access_token": "tok"}
IG = {"platform": "instagram", "access_token": "tok"}


def test_whatsapp_photo_is_kept_and_described():
    db, mid = run(_db([{"type": "image", "media_id": "m1", "mime_type": "image/jpeg"}], "[Photo]"))
    n, atts, put, client = _store(db, mid, WA, AsyncMock(return_value=(_png(), "image/jpeg")),
                                  {"url": "https://lookaside/x", "mime_type": "image/jpeg", "file_size": 100})
    assert n == 1
    a = atts[0]
    assert a["status"] == "stored" and a["key"].startswith(f"inbox-media/{WS}/") and a["key"].endswith(".jpg")
    assert a["description"].startswith("A red leather handbag")
    # Meta's media id → link, fetched with the business's token.
    assert "m1" in client.get.call_args.args[0]
    put.assert_awaited_once()


def test_whatsapp_document_keeps_its_name_and_is_not_described():
    db, mid = run(_db([{"type": "document", "media_id": "m2", "mime_type": "application/pdf",
                        "filename": "invoice.pdf"}], "[Document]"))
    describe = AsyncMock()
    with patch.object(media, "describe_photo", describe):
        n, atts, put, _ = _store(db, mid, WA, AsyncMock(return_value=(b"%PDF", "application/pdf")),
                                 {"url": "https://lookaside/y"})
    assert atts[0]["key"].endswith(".pdf") and atts[0]["filename"] == "invoice.pdf"
    assert put.call_args.args[3] == "invoice.pdf" and put.call_args.args[4] == "document"


def test_instagram_file_link_is_fetched_and_called_a_document():
    db, mid = run(_db([{"type": "file", "payload": {"url": "https://cdn.ig/f.pdf"}}]))
    download = AsyncMock(return_value=(b"%PDF", "application/pdf"))
    n, atts, _, _ = _store(db, mid, IG, download)
    assert n == 1 and atts[0]["type"] == "document"
    assert download.call_args.args[1] == "https://cdn.ig/f.pdf"


def test_shares_and_reels_are_left_alone():
    db, mid = run(_db([{"type": "share", "payload": {"url": "https://instagram.com/p/x"}}]))
    download = AsyncMock()
    n, atts, _, _ = _store(db, mid, IG, download)
    assert n == 0 and "key" not in atts[0]
    download.assert_not_called()


def test_too_large_and_failures_are_marked_not_raised():
    db, mid = run(_db([{"type": "video", "media_id": "m3"}, {"type": "image", "media_id": "m4"}]))
    download = AsyncMock(side_effect=[ValueError("too_large"), RuntimeError("boom")])
    n, atts, _, _ = _store(db, mid, WA, download, {"url": "https://lookaside/z"})
    assert n == 0
    assert atts[0]["status"] == "too_large" and atts[1]["status"] == "unavailable"


def test_a_photo_that_cannot_be_described_is_still_kept():
    db, mid = run(_db([{"type": "image", "media_id": "m1"}]))
    cm, _ = _client({"url": "https://lookaside/x"})
    with patch.dict("os.environ", {"S3_MEDIA_BUCKET": "bucket"}), \
            patch.object(media.httpx, "AsyncClient", return_value=cm), \
            patch.object(media, "_download", AsyncMock(return_value=(_png(), "image/png"))), \
            patch.object(media, "_put", AsyncMock()), \
            patch.object(media, "describe_photo", AsyncMock(side_effect=RuntimeError("model down"))):
        assert run(media.store_attachments(db, WA, mid)) == 1
    a = run(db[MESSAGES].find_one({"_id": ObjectId(mid)}))["attachments"][0]
    assert a["status"] == "stored" and not a.get("description")
    assert "couldn't see" in media.as_text([a])


def test_display_never_leaks_keys_or_meta_ids():
    with patch.object(media, "signed_url", return_value="https://signed"):
        d = media.for_display({"type": "file", "key": "inbox-media/x", "media_id": "m", "payload": {"url": "u"},
                               "filename": "a.pdf", "size": 3, "status": "stored"})
    assert d == {"type": "document", "mime_type": "", "filename": "a.pdf", "size": 3, "url": "https://signed",
                 "status": "stored", "description": ""}
    assert media.signed_url({}) == ""


def test_jane_reads_photos_as_their_description():
    from app.agents.inbox import agent
    db, _ = run(_db([{"type": "image", "description": "A red handbag."}]))   # Instagram: no text at all
    run(db[MESSAGES].insert_one({"workspace_id": WS, "conversation_id": "c1", "direction": "inbound",
                                 "text": "[Document] here", "received_at": 2,
                                 "attachments": [{"type": "document", "filename": "list.pdf"}]}))
    hist = run(agent._history(db, WS, "c1"))
    assert hist[0]["text"] == "[The customer's photo shows: A red handbag.]"
    assert 'document "list.pdf" you can\'t open' in hist[1]["text"] and hist[1]["text"].startswith("[Document] here")


def test_text_only_messages_read_exactly_as_before():
    from app.agents.inbox import agent
    db, _ = run(_db([], "Do you deliver to Lekki?"))
    assert run(agent._history(db, WS, "c1"))[0]["text"] == "Do you deliver to Lekki?"


def test_whatsapp_document_filename_is_parsed():
    payload = {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "messages", "value": {
        "metadata": {"phone_number_id": "pn"}, "contacts": [],
        "messages": [{"from": "234", "id": "wamid.1", "type": "document", "timestamp": "1700000000",
                      "document": {"id": "m9", "mime_type": "application/pdf", "filename": "order.pdf"}}]}}]}]}
    ev = whatsapp.parse(payload)[0]
    assert ev["attachments"] == [{"type": "document", "media_id": "m9", "mime_type": "application/pdf",
                                  "filename": "order.pdf"}]


def test_photo_description_uses_the_small_vision_model():
    create = AsyncMock(return_value=MagicMock(choices=[MagicMock(message=MagicMock(content=" A blue shoe. "))]))
    fake = MagicMock()
    fake.chat.completions.create = create
    with patch("openai.AsyncOpenAI", return_value=fake):
        assert run(media.describe_photo(_png())) == "A blue shoe."
    content = create.call_args.kwargs["messages"][0]["content"]
    assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_old_messages_without_a_kept_file_say_unavailable_not_loading():
    assert media.for_display({"type": "image", "media_id": "m"}, recent=True)["status"] == "pending"
    assert media.for_display({"type": "image", "media_id": "m"}, recent=False)["status"] == "unavailable"
