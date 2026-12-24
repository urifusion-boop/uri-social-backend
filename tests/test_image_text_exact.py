"""The Text button's reader: every line of the design, exactly as drawn (typos kept), and edits never touch packaging words."""
import asyncio

import pytest
from types import SimpleNamespace

from app.agents.social_media_manager.routers import complete_social_manager as csm
from app.agents.social_media_manager.services.image_editing_service import ImageEditingService
import app.services.AIService as ai


def test_the_reader_asks_for_every_line_exactly_as_drawn(monkeypatch):
    seen = {}

    def create(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="MERRY CHRISTMAS!\nwww.macsriusvilledates.com\n"))])
    monkeypatch.setattr(ai, "client", SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    out = asyncio.run(csm.extract_image_text(image_url="https://example.com/a.webp", token={"user_id": "u1"}))
    body = getattr(out, "body", b"").decode() if hasattr(out, "body") else str(out)
    assert "macsriusvilledates" in body                                      # handed on as read, typo and all
    text, picture = seen["messages"][0]["content"]
    assert picture["image_url"] == {"url": "https://example.com/a.webp", "detail": "high"}
    assert seen["reasoning_effort"] == "low" and seen["max_tokens"] >= 800
    assert seen["model"] == csm.ai_models.DEEP                               # the small model kept "fixing" typos
    for must in ("EXACTLY", "spelling mistake", "Never correct", "Miss nothing", "packaging", "logo"):
        assert must in text["text"]


def test_an_edit_leaves_the_words_on_the_products_alone():
    prompt = ImageEditingService.build_text_edit_prompt("MERRY CHRISTMAS!\nwww.macariusvilledates.com")
    assert "WORDS ON THE PRODUCTS ARE NOT TEXT TO REPLACE" in prompt and "never remove, change or redraw them" in prompt


# ── the edit is told the exact change, and checked ───────────────────────────

from app.agents.social_media_manager.services import image_text  # noqa: E402
from tests.test_image_edit_confirm import Db, _draft, _png, _run, ImageEditingService as IES  # noqa: E402

BEFORE = "Happy\nTuesday\nA new day to build,\nYou’ve got this!\nwww.docerlity.com"
AFTER = "Happy\nTuesday\nA new day to build,\nYou’ve got this!\nwww.docerity.com"


def test_changes_name_the_one_letter_fix_and_nothing_else():
    assert image_text.changes(BEFORE, AFTER) == [("www.docerlity.com", "www.docerity.com")]
    assert image_text.changes(BEFORE, BEFORE) == []
    assert image_text.changes("A\nB", "A\nB\nC") == [("", "C")] and image_text.changes("A\nB", "A") == [("B", "")]
    block = image_text.changes_block([("www.docerlity.com", "www.docerity.com")])
    assert 'Change "www.docerlity.com" to "www.docerity.com"' in block and "w w w . d o c e r i t y . c o m" in block
    assert "single letter" in block
    assert block in IES.build_text_edit_prompt(AFTER, block)


def test_missed_spots_a_change_that_did_not_land():
    want = [("www.docerlity.com", "www.docerity.com")]
    assert image_text.missed(BEFORE, want) == want
    assert image_text.missed(AFTER, want) == []
    assert image_text.missed("A\nB", [("B", "")]) == [("B", "")] and image_text.missed("A", [("B", "")]) == []


@pytest.fixture
def picture(monkeypatch):
    """A picture whose text is BEFORE until an edit lands; the first edit can be made to miss."""
    state = {"text": {"https://x/old.png": BEFORE}, "prompts": [], "quality": [], "misses": 1}

    async def read(url):
        return state["text"][url]

    async def download(url):
        return _png()

    async def edit_api(**kw):
        n = len(state["prompts"]) + 1
        state["prompts"].append(kw["prompt"])
        state["quality"].append(kw.get("quality", "medium"))
        url = f"https://x/edit{n}.png"
        state["text"][url] = BEFORE if n <= state["misses"] else AFTER
        return {"image_url": url, "background_image_url": None, "logo_placement": None}

    async def save_version(**kw):
        pass
    monkeypatch.setattr(image_text, "read", read)
    monkeypatch.setattr(IES, "_download_image", staticmethod(download))
    monkeypatch.setattr(IES, "_call_edit_api", staticmethod(edit_api))
    monkeypatch.setattr(IES, "save_image_version", staticmethod(save_version))
    return state


def _text_edit(db):
    return _run(IES.edit_image_for_draft(draft_id="d1", user_id="u1", feedback=AFTER, db=db, force_category="text_edit"))


def test_a_one_letter_fix_that_misses_is_tried_again_and_lands(picture):
    db = Db(_draft())
    r = _text_edit(db)
    assert r["responseData"]["image_url"] == "https://x/edit2.png"                       # the second try, which landed
    first, second = picture["prompts"]
    assert 'Change "www.docerlity.com" to "www.docerity.com"' in first
    assert "A FIRST ATTEMPT GOT THIS WRONG" in second and '"www.docerity.com"' in second
    assert picture["quality"] == ["medium", "high"]                                      # the retry is at high quality


def test_a_stubborn_fix_gets_a_third_try_and_lands(picture):
    picture["misses"] = 2                                                                # Macariusville, prod 24 Dec
    r = _text_edit(Db(_draft()))
    assert r["responseData"]["image_url"] == "https://x/edit3.png" and picture["quality"] == ["medium", "high", "high"]


def test_it_stops_after_three_tries_and_keeps_a_picture(picture):
    picture["misses"] = 9
    r = _text_edit(Db(_draft()))
    assert r["responseData"]["image_url"] and len(picture["prompts"]) == 3


def test_a_fix_that_lands_first_time_is_not_redone(picture):
    picture["misses"] = 0
    r = _text_edit(Db(_draft()))
    assert r["responseData"]["image_url"] == "https://x/edit1.png" and len(picture["prompts"]) == 1


def test_no_change_means_no_extra_instructions(picture):
    _run(IES.edit_image_for_draft(draft_id="d1", user_id="u1", feedback=BEFORE, db=Db(_draft()), force_category="text_edit"))
    assert len(picture["prompts"]) == 1 and "THE CHANGES TO MAKE" not in picture["prompts"][0]
