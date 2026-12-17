"""Describe Edit must go through after the user presses Proceed.

Live-reported (staging, 17 Dec): a second "add/remove something" edit showed
the credit warning, and Proceed just showed the same warning again, forever —
the request carried nothing saying the user had already agreed. `confirmed`
now does. Also covers a confirmed full redesign, whose helper returns None
(it was written as a background task) and used to be returned as the response.
"""
import asyncio
import io

import pytest
from PIL import Image

from app.agents.social_media_manager.services import image_editing_service as ies
from app.agents.social_media_manager.services.image_editing_service import ImageEditingService


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _png():
    b = io.BytesIO()
    Image.new("RGB", (1080, 1350), "white").save(b, "PNG")
    return b.getvalue()


class Coll:
    def __init__(self, doc=None):
        self.doc = doc
        self.sets = []

    async def find_one(self, *a, **k):
        return self.doc

    async def update_one(self, q, u):
        self.sets.append(u.get("$set", {}))
        if self.doc is not None:
            self.doc.update(u.get("$set", {}))

    async def insert_one(self, d):
        pass

    async def update_many(self, q, u):
        pass


class Db(dict):
    def __init__(self, draft):
        super().__init__()
        self["content_drafts"] = Coll(draft)

    def __getitem__(self, k):
        return self.setdefault(k, Coll())


@pytest.fixture
def charged(monkeypatch):
    calls = []

    async def has(uid, n):
        return True

    async def deduct(**kw):
        calls.append(kw)

    monkeypatch.setattr(ies.credit_service, "check_sufficient_credits", has)
    monkeypatch.setattr(ies.credit_service, "deduct_credit", deduct)

    async def download(url):
        return _png()

    async def edit_api(**kw):
        return {"image_url": "https://x/new.png", "background_image_url": None, "logo_placement": None}

    async def save_version(**kw):
        pass

    monkeypatch.setattr(ImageEditingService, "_download_image", staticmethod(download))
    monkeypatch.setattr(ImageEditingService, "_call_edit_api", staticmethod(edit_api))
    monkeypatch.setattr(ImageEditingService, "save_image_version", staticmethod(save_version))
    return calls


def _draft(**extra):
    d = {"id": "d1", "user_id": "u1", "image_url": "https://x/old.png", "image_version": 2, "content_edit_count": 1}
    d.update(extra)
    return d


def _edit(db, **kw):
    return _run(ImageEditingService.edit_image_for_draft(
        draft_id="d1", user_id="u1", feedback="Add a red balloon", db=db, force_category="content_edit", **kw))


def test_second_content_edit_warns_first(charged):
    r = _edit(Db(_draft()))
    assert r["responseData"]["warning"] == "content_edit_warning" and r["responseData"]["needs_confirmation"]
    assert charged == []


def test_second_content_edit_runs_after_proceed_and_takes_one_credit(charged):
    db = Db(_draft())
    r = _edit(db, confirmed=True)
    assert r["status"] and "warning" not in r["responseData"]
    assert r["responseData"]["image_url"] == "https://x/new.png"
    assert r["responseData"]["version"] == 3
    assert len(charged) == 1
    assert db["content_drafts"].doc["content_edit_count"] == 2


def test_edit_charges_use_a_reason_the_credit_log_accepts(charged):
    from typing import get_args
    from app.domain.models.billing_models import CreditTransaction
    allowed = set(get_args(CreditTransaction.model_fields["reason"].annotation))
    _edit(Db(_draft()), confirmed=True)
    assert charged and all(c["reason"] in allowed for c in charged)


def test_edits_keep_working_again_and_again(charged):
    db = Db(_draft())
    for n in range(3):
        r = _edit(db, confirmed=True)
        assert "warning" not in r["responseData"] and r["responseData"]["image_url"]
    assert db["content_drafts"].doc["image_version"] == 5
    assert len(charged) == 3


def test_free_edits_never_warn(charged):
    db = Db(_draft())
    for _ in range(3):
        r = _run(ImageEditingService.edit_image_for_draft(
            draft_id="d1", user_id="u1", feedback="Make the background blue", db=db, force_category="style_edit"))
        assert "warning" not in r["responseData"] and r["responseData"]["image_url"]
    assert charged == []


def test_confirmed_redesign_returns_the_new_picture_and_charges_once(charged, monkeypatch):
    db = Db(_draft())

    async def regen(draft_id, user_id, feedback, db):
        await db["content_drafts"].update_one({}, {"$set": {"image_url": "https://x/redo.png", "image_failed": False}})

    from app.agents.social_media_manager.services.image_content_service import ImageContentService
    monkeypatch.setattr(ImageContentService, "regenerate_image_for_draft", staticmethod(regen))
    r = _run(ImageEditingService.edit_image_for_draft(
        draft_id="d1", user_id="u1", feedback="Start over", db=db, force_category="full_redesign"))
    assert r["responseData"]["warning"] == "confirm_redesign" and charged == []
    r = _run(ImageEditingService.edit_image_for_draft(
        draft_id="d1", user_id="u1", feedback="Start over", db=db, force_category="full_redesign", confirmed=True))
    assert "warning" not in r["responseData"] and r["responseData"]["image_url"]
    assert r["responseData"]["image_url"] == "https://x/redo.png"
    assert len(charged) == 1


def test_failed_redesign_charges_nothing(charged, monkeypatch):
    db = Db(_draft())

    async def regen(draft_id, user_id, feedback, db):
        await db["content_drafts"].update_one({}, {"$set": {"image_failed": True}})

    from app.agents.social_media_manager.services.image_content_service import ImageContentService
    monkeypatch.setattr(ImageContentService, "regenerate_image_for_draft", staticmethod(regen))
    r = _run(ImageEditingService.edit_image_for_draft(
        draft_id="d1", user_id="u1", feedback="Start over", db=db, force_category="full_redesign", confirmed=True))
    assert not r["status"]
    assert charged == []
