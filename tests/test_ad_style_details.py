"""The event date, the censored cover and the chat and AI-answer copy come out right."""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app.agents.jane_ads import vsg01_orchestrator as v
from app.agents.jane_ads.ad_formats import borrowed_interface, censored_item, event_promo
from app.agents.jane_ads.ad_formats._type import text_width
from app.agents.jane_ads.ad_formats.event_promo import BODY_FAMILY
from app.agents.jane_ads.ad_formats.legibility import check_legibility
from app.agents.jane_ads.ad_formats.tokens import PLACEHOLDER_TOKENS as T

PHOTO = "https://x.test/p.png"


def texts(doc):
    return [l for l in doc["layers"] if l["type"] == "text"]


def test_a_long_event_date_stays_inside_its_pill_and_is_all_there():
    doc = event_promo.build_document("Stop losing sales", "Workshop", "Saturday 19 December 2026", tokens=T,
                                     host_photo_url=PHOTO, host_name="Amaka")
    lines = [l for l in texts(doc) if any(w in l["content"].split() for w in ("Saturday", "December", "2026"))]
    assert " ".join(" ".join(l["content"].split()) for l in lines) == "Saturday 19 December 2026"
    pills = [l for l in doc["layers"] if l["type"] == "shape"]
    for line in lines:
        widest = max(text_width(x, BODY_FAMILY, line["font_size"], 800) for x in line["content"].split("\n"))
        assert any(p["x"] <= line["x"] and line["x"] + widest <= p["x"] + p["width"]
                   and p["y"] <= line["y"] <= p["y"] + p["height"] and p["width"] < 600 for p in pills), line


def test_the_chat_shows_who_the_customer_is_talking_to():
    turns = [("them", "Can I see all my chats together?", "9:02"), ("us", "Yes, in one inbox", "9:03"),
             ("them", "Nice, how do I start?", "9:04"), ("us", "Send us your shop name", "9:05")]
    doc = borrowed_interface.build_document(turns, tokens=T, business_name="Uri Social")
    by = {l["content"].replace("\n", " "): l for l in texts(doc)}
    assert by["Uri Social"]["y"] < by["Can I see all my chats together?"]["y"]
    assert by["Can I see all my chats together?"]["x"] > by["Yes, in one inbox"]["x"]
    assert check_legibility(doc, T) == []


def test_the_cover_hides_every_square_named():
    x, y, w, h = v._cells_to_box(["F3", "G3", "F4", "G4", "F5", "G5"], (1080, 733), 12, 8)
    assert x <= 450 and x + w >= 630 and y <= 184 and y + h >= 458
    assert v._cells_to_box(["Z9", "", None], (1080, 733), 12, 8) is None
    x, y, w, h = v._cells_to_box(["A1", "L8"], (1080, 733), 12, 8)
    assert w <= 648 and h <= 440
    x, y, w, h = v._cells_to_box(["L8"], (1080, 733), 12, 8)
    assert x + w <= 1080 and y + h <= 733


def test_no_price_in_the_teaser():
    with pytest.raises(Exception):
        censored_item.build_document(PHOTO, 10, 10, 100, 100, "Friday", "the new lid", tokens=T, teaser="Our new price")


TURNS = [("them", "Do you have the tote bag?", "9:02"), ("us", "Yes, two left", "9:03"), ("them", "Great", "9:04"),
         ("us", "Send your address", "9:05")]
ANSWER = {"question": "How do I buy an estate?", "advice": "Check the title.", "offer": "We sell estates."}


@pytest.mark.parametrize("build,content,value", [
    ("_build_borrowed_interface", "_content_borrowed_interface", TURNS),
    ("_build_ai_answer", "_content_ai_answer", ANSWER)])
@pytest.mark.parametrize("checks,made,calls", [([(True, "")], True, 1), ([(False, "a bag"), (True, "")], True, 2),
                                               ([(False, "a bag"), (False, "a bag")], False, 2)])
def test_an_ad_about_something_else_is_redone_once_then_dropped(build, content, value, checks, made, calls):
    writer = AsyncMock(return_value=value)
    with patch.object(v, content, new=writer), patch.object(v, "_about_this_ad", new=AsyncMock(side_effect=checks)), \
            patch.object(v, "_generate_elegant_background", new=AsyncMock(return_value=None)):
        doc = asyncio.run(getattr(v, build)("Uri Social", "software", "One inbox for small shops", T))
    assert bool(doc) is made and writer.await_count == calls
    if calls == 2:
        assert "a bag" in str(writer.await_args_list[1])


def test_a_failed_check_never_stops_the_ad():
    with patch.object(v, "_call_content_model", new=AsyncMock(return_value=None)):
        assert asyncio.run(v._about_this_ad("x", "Uri", "d")) == (True, "")


def test_a_chat_where_one_side_talks_twice_or_stops_mid_sentence_is_redone():
    cut = [("them", "Hi, what do you do?", "1"), ("us", "We bring your WhatsApp, Instagram and", "2"),
           ("us", "Facebook messages into one place", "3")]
    assert "take turns" in v._chat_flaw(cut)
    assert "middle of a sentence" in v._chat_flaw(cut[:2])
    assert v._chat_flaw(TURNS) == ""
    writer = AsyncMock(side_effect=[cut, TURNS])
    with patch.object(v, "_content_borrowed_interface", new=writer), \
            patch.object(v, "_about_this_ad", new=AsyncMock(return_value=(True, ""))), \
            patch.object(v, "_generate_elegant_background", new=AsyncMock(return_value=None)):
        doc = asyncio.run(v._build_borrowed_interface("Uri Social", "software", "d", T))
    assert "Yes, two left" in [l["content"] for l in texts(doc)]


def test_four_full_length_messages_fit_under_the_name():
    long = "All your WhatsApp, Instagram and Facebook chats in one inbox"
    assert len(long) == 60
    turns = [(who, long, "10:41 AM") for who in ("them", "us", "them", "us")]
    assert borrowed_interface.build_document(turns, tokens=T, business_name="Uri Social")


def test_an_ai_answer_too_long_for_the_screen_is_asked_for_again_shorter():
    writer = AsyncMock(side_effect=[{**ANSWER, "advice": "word " * 60}, ANSWER])
    with patch.object(v, "_content_ai_answer", new=writer), \
            patch.object(v, "_about_this_ad", new=AsyncMock(return_value=(True, ""))):
        assert asyncio.run(v._build_ai_answer("Uri Social", "software", "d", T))
    assert "too long" in str(writer.await_args_list[1])
