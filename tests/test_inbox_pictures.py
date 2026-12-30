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
    assert run(db[CONVERSATIONS].find_one({"_id": ObjectId(cid)})).get("item_shown_at"), "Insights counts this chat as interested"


def test_a_photo_that_fails_never_unsends_the_reply(db, sent):
    async def broken(conv, account, url, caption=""):
        raise Exception("WhatsApp rejected the message: bad image")
    cid = _conv(db)
    rec = run(send_reply(db, WS, cid, "Here it is.", "k2", "user_1", sent["text"], pictures=PIC,
                         picture_transport=broken))
    assert rec["delivery"] == "accepted" and rec["pictures"][0]["delivery"] == "failed"
    assert "bad image" in rec["pictures"][0]["failure_reason"]
    assert not run(db[CONVERSATIONS].find_one({"_id": ObjectId(cid)})).get("item_shown_at")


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
    assert wig["picture"] == WIG and wig["pictures"][0]["url"] == WIG
    # the wig has two photos, so the source lists them as sendable ids, not just the main one
    assert "show_pictures" in wig["text"] and "catalog:wig1#1" in wig["text"]


# ── Jane can send every colour/design, and the exact one a customer asks for ─────────────────────

GOLD = "https://cdn.example.com/catalog/watch-gold.jpg"
SILVER = "https://cdn.example.com/catalog/watch-silver.jpg"


def test_image_labels_are_flexible_and_optional():
    from app.agents.catalog.models import normalize_item
    base = {"name": "Female wristwatch", "item_type": "physical", "category": "Watches",
            "description": "Classic female wristwatch.", "price": 15000, "currency": "NGN",
            "images": [GOLD, SILVER]}
    # a list aligned to the images, or a dict by position — both work, and a vendor may label just some
    assert normalize_item({**base, "image_labels": ["gold", "silver"]})["image_labels"] == {"0": "gold", "1": "silver"}
    assert normalize_item({**base, "image_labels": {"1": "silver"}})["image_labels"] == {"1": "silver"}
    assert normalize_item(base)["image_labels"] == {}      # none is fine


def test_every_photo_is_exposed_with_its_label():
    item = {"_id": "w1", "name": "Female wristwatch", "price": 15000, "currency": "NGN",
            "images": [GOLD, SILVER], "image_labels": {"0": "gold", "1": "silver"}}
    entries = pictures.item_photo_entries(item)
    assert [e["url"] for e in entries] == [GOLD, SILVER]
    assert [e["label"] for e in entries] == ["gold", "silver"]
    note = pictures.photo_source_note("w1", entries)
    # both photos are listed as sendable ids, tagged with their colour
    assert "catalog:w1 (gold)" in note and "catalog:w1#1 (silver)" in note
    # a single photo keeps the simple wording; none says there is none
    assert "catalog:" not in pictures.photo_source_note("w1", entries[:1])
    assert "none yet" in pictures.photo_source_note("w1", [])


def test_jane_sends_the_colour_the_customer_asked_for():
    item = {"_id": "w1", "name": "Female wristwatch", "price": 15000, "currency": "NGN",
            "images": [GOLD, SILVER], "image_labels": {"0": "gold", "1": "silver"}}
    src = {"id": "catalog:w1", "label": "Catalog · Female wristwatch", "approved": True,
           "price_or_stock": False, "text": "", "item_id": "w1", "item_name": "Female wristwatch",
           "picture": GOLD, "pictures": pictures.item_photo_entries(item), "caption": "Female wristwatch"}
    known = {src["id"]: src}
    for i, pic in enumerate(src["pictures"]):
        if i:
            known[f"catalog:w1#{i}"] = {"id": f"catalog:w1#{i}", "approved": True, "price_or_stock": False,
                                        "item_id": "w1", "item_name": "Female wristwatch", "picture": pic["url"],
                                        "caption": f"Female wristwatch — {pic['label']}"}
    # the model picks the silver id — the silver photo is sent, not the main gold one
    out = agent._pictures_to_show(["catalog:w1#1"], {}, known)
    assert [p["url"] for p in out] == [SILVER]
    assert out[0]["item_id"] == "w1" and "silver" in out[0]["caption"]
    # "show me both" → both colours, main first
    both = agent._pictures_to_show(["catalog:w1", "catalog:w1#1"], {}, known)
    assert [p["url"] for p in both] == [GOLD, SILVER]


# ── Improvements: every photo of an item, narrowing by look, skipping receipts, team uploads ────

def test_the_close_look_uses_every_photo_of_an_item(db, photo_world):
    seen = {}

    async def ask(customer, theirs):
        seen["photos"] = [len(pics) for _, pics in theirs]
        return {"item": 1, "verdict": "same"}
    run(pictures.match_photo(db, WS, _png(), "a ginger wig", ask=ask))
    assert seen["photos"] == [2]          # the wig's main photo and its second angle


def _big_catalog(db, n=20):
    run(db[ITEMS].insert_many([
        {"_id": f"it{k}", "business_id": WS, "status": "active", "name": f"Style {k}", "item_type": "physical",
         "category": "Wigs", "description": "", "images": [f"https://cdn/{k}.jpg"], "price": 1000 + k,
         "currency": "NGN", "sku": "", "pricing_model": "fixed"} for k in range(n)]))


def test_a_big_catalog_is_narrowed_by_look_even_when_no_word_matches(db, photo_world):
    _big_catalog(db)
    looked = {}

    async def look(customer, sheets):
        looked["sheets"] = len(sheets)
        return {"tiles": [5]}             # the fifth tile looks like it

    async def ask(customer, theirs):
        ask.names = [i["name"] for i, _ in theirs]
        return {"item": 1, "verdict": "same"}
    m = run(pictures.match_photo(db, WS, _png(), "a purple curly thing nobody named", ask=ask, look=look))
    assert looked["sheets"] == 1
    assert m["verdict"] == "same" and m["name"] == ask.names[0]
    assert len(ask.names) <= pictures.MATCH_CANDIDATES


def test_catalog_thumbnails_are_made_once(db, monkeypatch):
    calls = {"n": 0}

    async def download(url):
        calls["n"] += 1
        return _png(), "image/jpeg"
    monkeypatch.setattr(pictures, "_download", download)
    run(pictures._catalog_thumb(db, WIG, 128))
    run(pictures._catalog_thumb(db, WIG, 128))
    assert calls["n"] == 1


def test_a_receipt_or_document_is_not_compared_with_the_catalog(db, photo_world):
    async def ask(customer, theirs):
        raise AssertionError("should not be asked")
    assert run(pictures.match_photo(db, WS, _png(), "[payment] Transfer of ₦75,000 to Naomi", ask=ask)) is None
    assert run(pictures.match_photo(db, WS, _png(), "[document] An invoice", ask=ask)) is None
    assert pictures.worth_matching("[product] A ginger wig") and pictures.worth_matching("a ginger wig")


def test_the_kind_tag_is_taken_off_the_description():
    assert media._KIND_TAG.sub("", "[product] A ginger wig", count=1) == "A ginger wig"


def test_a_team_photo_is_saved_as_jpeg_and_sent_like_a_catalog_photo(db, monkeypatch):
    async def upload(data, folder="", resource_type="image"):
        assert Image.open(io.BytesIO(data)).format == "JPEG" and folder.endswith(WS)
        return "https://bucket/team.jpg"
    import app.utils.s3_upload as s3
    monkeypatch.setattr(s3, "upload_bytes", upload)
    cid = _conv(db)
    up = run(pictures.save_team_photo(db, WS, cid, _png(fmt="PNG"), "shelf.png", "u1"))
    assert up["url"] == "https://bucket/team.jpg"
    got = run(pictures.resolve(db, WS, [{"upload_id": up["upload_id"]}]))
    assert got[0]["url"] == "https://bucket/team.jpg" and got[0]["item_id"] == ""
    assert run(pictures.resolve(db, "someone_else", [{"upload_id": up["upload_id"]}])) == []
    with pytest.raises(ValueError):
        run(pictures.save_team_photo(db, WS, cid, b"not a picture", "x.png", "u1"))
    d = media.for_display({"type": "image", "url": "https://bucket/team.jpg", "team_photo": True})
    assert d["url"] == "https://bucket/team.jpg"
    assert media.as_text([{"type": "image", "team_photo": True}]) == "[The business sent a photo.]"


# ── Asked again: send it again, like a person would (18 Dec 2026) ─────────────────────────────────

def test_send_it_again_resends_the_photo_instead_of_scroll_up():
    history = [{"direction": "outbound", "text": "Here's the Ginger Bone Straight."},
               {"direction": "inbound", "text": "Send me a picture of the ginger bone straight"}]
    llm = _llm({"reply": "I shared the Ginger Bone Straight photo earlier in this chat—please scroll up to view it.",
                "action": "answer", "cited": ["S1"], "confidence": 90, "unanswered": [], "show_pictures": []})
    out = run(agent.draft_reply("Send it again", history, SOURCES, "dm", "whatsapp", "Naomi's", llm))
    assert [p["item_id"] for p in out["pictures"]] == ["wig1"]
    assert out["text"] == "Here's the Ginger Bone Straight again."
    assert "scroll" not in out["text"].lower() and out["action"] == "answer"
    assert "send it again the same way" in llm.system and "no dashes" in llm.system


def test_pointing_back_with_no_photo_to_send_goes_to_a_person():
    llm = _llm({"reply": "The photo is earlier in this chat, please scroll up a little to see it again.",
                "action": "answer", "cited": [], "confidence": 90, "unanswered": [], "show_pictures": []})
    out = run(agent.draft_reply("Send it again", [], SOURCES[2:], "dm", "whatsapp", "N", llm))
    assert out["pictures"] == [] and out["action"] == "handoff" and "scroll" not in out["text"].lower()


def test_pointing_back_keeps_the_rest_of_the_answer():
    llm = _llm({"reply": "It's N75,000. I sent the photo above. We deliver in Lagos.", "action": "answer",
                "cited": ["S1"], "confidence": 90, "unanswered": [], "show_pictures": ["S1"]})
    out = run(agent.draft_reply("price and pic?", [], SOURCES, "dm", "whatsapp", "N", llm))
    assert out["text"] == "Here's the Ginger Bone Straight again. It's N75,000. We deliver in Lagos."


def test_replies_read_like_a_person_typed_them():
    h = agent.human_text
    assert h("It means we're checking—Bonestraight is listed at N90,000.") == \
        "It means we're checking, Bonestraight is listed at N90,000."
    assert h("Open Mon–Fri, N5,000–N7,000 a set.") == "Open Mon to Fri, N5,000 to N7,000 a set."
    assert h("Great question! We deliver in Lagos. I hope this helps.") == "We deliver in Lagos."
    assert h("Certainly! It's N75,000. Feel free to ask anything else.") == "It's N75,000."
    assert h("Our well-known 2-day delivery") == "Our well-known 2-day delivery"
    assert h("Account: 0123456789\nBank: GTBank") == "Account: 0123456789\nBank: GTBank"
    assert h("Thanks for reaching out!") == "Thanks for reaching out!"  # nothing else left: kept
    # Common AI-sounding filler is dropped so the reply reads like a person, not a bot.
    assert h("Thank you for your message! The bracelet is N4,000.") == "The bracelet is N4,000."
    assert h("I'd be happy to help! We open at 9am.") == "We open at 9am."
    assert h("No problem. Delivery to Lekki is N2,500.") == "Delivery to Lekki is N2,500."
    assert h("I hope this message finds you well. Your order ships today.") == "Your order ships today."
    assert h("Happy to help!") == "Happy to help!"  # nothing else left: kept


def test_a_link_is_never_broken_by_tidying_the_reply():
    # A buy link mangled into "www. urisocial. com/shop/? s=…" opened nothing (30 Dec 2026).
    h = agent.human_text
    shop = "https://www.urisocial.com/shop/?s=zYd9gliZwUw23wSaf9Tjp-7P"
    out = h(f"You can browse what we have here: {shop}. The items you pick go into your order.")
    assert shop in out and "www. uri" not in out and "? s=" not in out
    # A bare www. link and an order link survive too, and filler is still dropped around them.
    assert h("Great question! Pay here https://www.urisocial.com/order/?t=abc-123 and you're set.") == \
        "Pay here https://www.urisocial.com/order/?t=abc-123 and you're set."
    assert h("See www.urisocial.com/shop/?s=tok for the range.") == \
        "See www.urisocial.com/shop/?s=tok for the range."
