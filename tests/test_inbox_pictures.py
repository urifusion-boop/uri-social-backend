"""Product pictures in Onebox (app/agents/inbox/pictures.py): Jane and the team send the catalog's own
photos, and a customer's photo is recognised against them. Fakes stand in for Meta, OpenAI and S3:
no credit is used."""
import asyncio
import io
from datetime import timedelta

import pytest
from bson import ObjectId
from mongomock_motor import AsyncMongoMockClient
from PIL import Image

from app.agents.catalog.models import ITEMS
from app.agents.inbox import agent, media, pictures
from app.agents.inbox.entities import CONVERSATIONS, MESSAGES, now
from app.agents.inbox.send import SendRefused, send_reply

WS = "ws_pics"
WIG = "https://cdn.example.com/catalog/ginger.jpg"


def run(coro):
    return asyncio.run(coro)


def _png(colour=(200, 120, 40), fmt="PNG"):
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), colour).save(buf, fmt)
    return buf.getvalue()


@pytest.fixture
def db():
    d = AsyncMongoMockClient()["pics"]
    run(d[ITEMS].insert_many([
        {"_id": "wig1", "business_id": WS, "status": "active", "name": "Ginger Bone Straight", "item_type": "physical",
         "category": "Wigs", "description": "Ginger bone straight human hair wig", "images": [WIG, WIG + "?2"],
         "price": 75000, "currency": "NGN", "sku": "", "pricing_model": "fixed"},
        {"_id": "wig2", "business_id": WS, "status": "active", "name": "Black Body Wave", "item_type": "physical",
         "category": "Wigs", "description": "Black body wave wig", "images": [], "price": 60000, "currency": "NGN",
         "sku": "", "pricing_model": "fixed"},
        {"_id": "other", "business_id": "someone_else", "status": "active", "name": "Ginger Bone Straight",
         "item_type": "physical", "category": "Wigs", "description": "", "images": ["https://x/y.jpg"],
         "price": 1, "currency": "NGN", "sku": "", "pricing_model": "fixed"},
    ]))
    return d


def _conv(db, platform="whatsapp", kind="dm"):
    doc = {"_id": ObjectId(), "workspace_id": WS, "kind": kind, "platform": platform, "external_thread_id": "234810",
           "channel_account_id": "acc", "status": "open", "reply_window_expires_at": now() + timedelta(hours=6)}
    run(db[CONVERSATIONS].insert_one(doc))
    return str(doc["_id"])


# ── Jane chooses photos only from catalog sources that have one ──────────────────────────────────

SOURCES = [
    {"id": "catalog:wig1", "label": "Catalog · Ginger Bone Straight", "text": "CATALOG ITEM: Ginger Bone Straight.",
     "approved": True, "price_or_stock": False, "item_id": "wig1", "item_name": "Ginger Bone Straight",
     "picture": WIG, "caption": "Ginger Bone Straight · ₦75,000"},
    {"id": "catalog:wig2", "label": "Catalog · Black Body Wave", "text": "CATALOG ITEM: Black Body Wave.",
     "approved": True, "price_or_stock": False, "item_id": "wig2", "item_name": "Black Body Wave",
     "picture": "", "caption": "Black Body Wave · ₦60,000"},
    {"id": "faq:1", "label": "FAQ", "text": "We deliver in Lagos.", "approved": True, "price_or_stock": False},
]


def _llm(answer):
    async def llm(system, user):
        llm.system = system
        return answer
    return llm


def test_jane_sends_the_photo_of_the_item_she_names():
    llm = _llm({"reply": "Here's the ginger bone straight.", "action": "answer", "cited": ["S1"], "confidence": 90,
                "unanswered": [], "show_pictures": ["S1"]})
    out = run(agent.draft_reply("Can I see a picture of it?", [], SOURCES, "dm", "whatsapp", "Naomi's", llm))
    assert out["pictures"] == [{"item_id": "wig1", "name": "Ginger Bone Straight", "url": WIG,
                                "caption": "Ginger Bone Straight · ₦75,000"}]
    assert "show_pictures" in llm.system and "Never say the team will send a photo" in llm.system


def test_items_without_a_photo_and_invented_ids_send_nothing():
    llm = _llm({"reply": "x", "action": "answer", "cited": [], "confidence": 90, "unanswered": [],
                "show_pictures": ["S2", "S3", "catalog:made-up", "https://evil.example/pic.jpg"]})
    assert run(agent.draft_reply("pics?", [], SOURCES, "dm", "whatsapp", "Naomi's", llm))["pictures"] == []


def test_a_public_comment_never_gets_photos():
    llm = _llm({"reply": "x", "action": "answer", "cited": ["S1"], "confidence": 90, "unanswered": [],
                "show_pictures": ["S1"]})
    out = run(agent.draft_reply("pics?", [], SOURCES, "comment", "instagram", "Naomi's", llm))
    assert out["pictures"] == [] and "show_pictures" not in llm.system


def test_at_most_three_photos_per_reply():
    many = [{**SOURCES[0], "id": f"catalog:w{i}", "item_id": f"w{i}"} for i in range(5)]
    llm = _llm({"reply": "x", "action": "answer", "cited": [], "confidence": 90, "unanswered": [],
                "show_pictures": [f"S{i}" for i in range(1, 6)]})
    assert len(run(agent.draft_reply("show me all", [], many, "dm", "whatsapp", "N", llm))["pictures"]) == 3


# ── No links to the chat they're already in ──────────────────────────────────────────────────────

def test_a_whatsapp_link_is_dropped_in_a_whatsapp_chat_only():
    text = "Message the team here: https://wa.me/message/PCA5HCTJTMA7I1"
    assert "wa.me" not in agent.drop_same_channel_links(text, "whatsapp")
    assert agent.drop_same_channel_links(text, "whatsapp").startswith("Message the team")
    assert agent.drop_same_channel_links(text, "instagram") == text
    assert "m.me" not in agent.drop_same_channel_links("Chat with us at https://m.me/naomis", "facebook")


def test_the_draft_never_sends_a_link_back_to_the_same_whatsapp():
    llm = _llm({"reply": "The team can share it: https://wa.me/message/PCA5", "action": "answer", "cited": [],
                "confidence": 90, "unanswered": []})
    assert "wa.me" not in run(agent.draft_reply("pics?", [], [], "dm", "whatsapp", "N", llm))["text"]


# ── Sending ──────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def sent(monkeypatch):
    out = {"pictures": [], "texts": []}

    async def ready(db, url):
        return url

    async def pic(conv, account, url, caption=""):
        out["pictures"].append((url, caption))
        return f"pic{len(out['pictures'])}"

    async def text(conv, account, body):
        out["texts"].append(body)
        return "txt1"
    monkeypatch.setattr(pictures, "sendable_url", ready)
    out["pic"], out["text"] = pic, text
    return out


PIC = [{"item_id": "wig1", "name": "Ginger Bone Straight", "url": WIG, "caption": "Ginger Bone Straight · ₦75,000"}]


def test_the_photo_follows_the_reply_and_shows_in_the_chat(db, sent):
    cid = _conv(db)
    rec = run(send_reply(db, WS, cid, "Here's the ginger bone straight.", "k1", "user_1", sent["text"],
                         pictures=PIC, picture_transport=sent["pic"]))
    assert rec["delivery"] == "accepted" and sent["texts"] and sent["pictures"] == [(WIG, PIC[0]["caption"])]
    shown = run(db[MESSAGES].find({"conversation_id": cid}).to_list(10))
    photo = [m for m in shown if m["attachments"]][0]
    assert photo["attachments"][0]["catalog_item_id"] == "wig1"
    assert media.for_display(photo["attachments"][0], message_id=str(photo["_id"]))["url"] == WIG


def test_a_photo_that_fails_never_unsends_the_reply(db, sent):
    async def broken(conv, account, url, caption=""):
        raise Exception("WhatsApp rejected the message: bad image")
    cid = _conv(db)
    rec = run(send_reply(db, WS, cid, "Here it is.", "k2", "user_1", sent["text"], pictures=PIC,
                         picture_transport=broken))
    assert rec["delivery"] == "accepted" and rec["pictures"][0]["delivery"] == "failed"
    assert "bad image" in rec["pictures"][0]["failure_reason"]


def test_photos_can_be_sent_on_their_own(db, sent):
    cid = _conv(db)
    rec = run(send_reply(db, WS, cid, "", "k3", "user_1", sent["text"], pictures=PIC, picture_transport=sent["pic"]))
    assert rec["delivery"] == "accepted" and rec["provider_message_id"] == "pic1" and sent["texts"] == []


def test_no_photos_in_a_public_comment(db, sent):
    cid = _conv(db, platform="instagram", kind="comment")
    with pytest.raises(SendRefused):
        run(send_reply(db, WS, cid, "", "k4", "user_1", sent["text"], pictures=PIC, picture_transport=sent["pic"]))


def test_the_team_can_only_send_this_businesss_own_catalog_photos(db):
    got = run(pictures.resolve(db, WS, [{"item_id": "wig1", "index": 1}, {"item_id": "other"},
                                        {"item_id": "wig2"}, {"item_id": "wig1", "index": 9}]))
    assert [(g["item_id"], g["url"]) for g in got] == [("wig1", WIG + "?2")]


def test_the_picker_lists_items_that_have_photos(db):
    names = [i["name"] for i in run(pictures.items_with_pictures(db, WS, ""))]
    assert names == ["Ginger Bone Straight"]
    assert [i["name"] for i in run(pictures.items_with_pictures(db, WS, "ginger"))] == ["Ginger Bone Straight"]


def test_a_webp_photo_becomes_a_jpeg_copy_once(db, monkeypatch):
    calls = {"upload": 0}

    async def download(url):
        return _png(fmt="WEBP"), "image/webp"

    async def upload(data, folder="", resource_type="image"):
        calls["upload"] += 1
        assert Image.open(io.BytesIO(data)).format == "JPEG"
        return "https://bucket/copy.jpg"
    monkeypatch.setattr(pictures, "_download", download)
    import app.utils.s3_upload as s3
    monkeypatch.setattr(s3, "upload_bytes", upload)
    assert run(pictures.sendable_url(db, "https://cdn/x.webp")) == "https://bucket/copy.jpg"
    assert run(pictures.sendable_url(db, "https://cdn/x.webp")) == "https://bucket/copy.jpg"
    assert calls["upload"] == 1


def test_a_jpeg_under_5mb_is_sent_as_it_is(db, monkeypatch):
    async def download(url):
        return _png(fmt="JPEG"), "image/jpeg"
    monkeypatch.setattr(pictures, "_download", download)
    assert run(pictures.sendable_url(db, WIG)) == WIG


# ── Recognising the customer's photo ────────────────────────────────────────────────────────────

@pytest.fixture
def photo_world(monkeypatch):
    async def download(url):
        return _png(), "image/jpeg"
    monkeypatch.setattr(pictures, "_download", download)


def _ask(answer):
    async def ask(customer, theirs):
        ask.names = [i["name"] for i, _ in theirs]
        return answer
    return ask


def test_a_customers_photo_of_an_item_in_stock_is_recognised(db, photo_world):
    ask = _ask({"item": 1, "verdict": "same"})
    m = run(pictures.match_photo(db, WS, _png(), "An orange-ginger straight wig", ask=ask))
    assert m == {"item_id": "wig1", "name": "Ginger Bone Straight", "verdict": "same"}
    assert ask.names == ["Ginger Bone Straight"]        # only items that have a photo, only this business's
    line = media.as_text([{"type": "image", "description": "An orange-ginger straight wig", "catalog_match": m}])
    assert "Ginger Bone Straight" in line and "the same product" in line


def test_similar_and_no_match_are_said_plainly(db, photo_world):
    similar = run(pictures.match_photo(db, WS, _png(), "a ginger wig", ask=_ask({"item": 1, "verdict": "similar"})))
    assert similar["verdict"] == "similar" and "similar, not the same" in pictures.match_line(similar)
    none = run(pictures.match_photo(db, WS, _png(), "a ginger wig", ask=_ask({"item": 0, "verdict": "none"})))
    assert none["verdict"] == "none" and "doesn't list it" in pictures.match_line(none)
    bad = run(pictures.match_photo(db, WS, _png(), "a ginger wig", ask=_ask({"item": 7, "verdict": "same"})))
    assert bad["verdict"] == "none"


def test_a_business_without_catalog_photos_is_not_asked_about(photo_world):
    empty = AsyncMongoMockClient()["empty"]
    assert run(pictures.match_photo(empty, WS, _png(), "a wig", ask=_ask({"item": 1, "verdict": "same"}))) is None


def test_jane_reads_a_sent_catalog_photo_as_sent_not_as_a_customer_photo():
    assert media.as_text([{"type": "image", "catalog_item_id": "wig1", "url": WIG}]) == "[Photo of this catalog item sent.]"


def test_customer_files_are_never_shown_by_a_public_link():
    d = media.for_display({"type": "image", "url": "https://cdn.meta/raw.jpg", "key": "inbox-media/x"},
                          message_id="m1")
    assert d["url"].startswith("/inbox/media/m1/")


# ── The catalog tells Jane which items have a photo ──────────────────────────────────────────────

def test_catalog_sources_carry_the_main_photo(db, monkeypatch):
    from app.agents.catalog import ai_tools, availability

    async def check(db_, ws, item_id, variant_id=None, now=None):
        return {"available": True, "reason": "", "source": "manual"}
    monkeypatch.setattr(availability, "check", check)
    monkeypatch.setattr(ai_tools, "customer_message", lambda item, res: "In stock.")
    src = run(ai_tools.catalog_sources(db, WS, "do you have the ginger bone straight wig"))
    wig = next(s for s in src if s["id"] == "catalog:wig1")
    assert wig["picture"] == WIG and "photo of this item can be sent" in wig["text"]
