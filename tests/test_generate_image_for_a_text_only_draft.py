"""The "Generate image" button on a draft made without an image (10 Dec 2026: a calendar draft
showed "No image" and the only way to get one was to create, and pay for, the draft again)."""
import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.agents.social_media_manager.routers import complete_social_manager as csm
from app.agents.social_media_manager.services.stuck_image_sweeper import mark_stuck_images

mongomock_motor = pytest.importorskip("mongomock_motor")
USER = "u1"
CTX = {"user_id": USER, "brand_id": f"brnd_personal_{USER}"}
DRAFT = {"id": "d1", "user_id": USER, "platform": "instagram", "post_type": "feed", "content": "The caption",
         "status": "draft", "request_id": "r1"}


async def press(db, ctx=CTX, draft_id="d1", fail=False):
    jobs = []

    async def image(**k):
        jobs.append(k)
    with (patch.object(csm, "_generate_image_bg", image),
          patch.object(csm, "_resolve_carousel_shared_context", AsyncMock(return_value={"shared": True})),
          patch("app.agents.social_media_manager.services.brand_profile_service.BrandProfileService.get",
                AsyncMock(side_effect=RuntimeError("db down") if fail else None, return_value={"status": False})),
          patch("app.services.CreditService.credit_service.deduct_credit", AsyncMock()) as paid,
          patch("app.services.TrialService.trial_service.deduct_trial_credit", AsyncMock()) as trial):
        try:
            await csm.generate_first_draft_image(draft_id, db=db, ctx=ctx)
        finally:
            await asyncio.sleep(0.01)
            paid.assert_not_called()
            trial.assert_not_called()
    return jobs


def run(test, *drafts):
    async def go():
        db = mongomock_motor.AsyncMongoMockClient()["t"]
        for d in drafts:
            await db["content_drafts"].insert_one(dict(d))
        await test(db)
    asyncio.run(go())


async def refused(db, status, **kw):
    with pytest.raises(HTTPException) as e:
        await press(db, **kw)
    assert e.value.status_code == status


def test_it_starts_one_free_image_and_a_second_press_is_refused():
    async def t(db):
        jobs = await press(db)
        assert len(jobs) == 1 and jobs[0]["draft_id"] == "d1" and jobs[0]["seed_content"] == "The caption"
        d = await db["content_drafts"].find_one({"id": "d1"})
        assert d["has_image"] is True and d["image_failed"] is False
        await refused(db, 409)
    run(t, DRAFT)


def test_a_calendar_draft_uses_its_ideas_image_direction_and_headline():
    async def t(db):
        await db["content_calendar_v2_plans"].insert_one({
            "plan_id": "p", **CTX, "items": [
                {"day_index": 0, "title": "Other", "ai_image_prompt": "a beach", "acted_on_draft_ids": ["x"]},
                {"day_index": 1, "title": "Desk", "ai_image_prompt": "a tidy desk", "acted_on_draft_ids": ["d1"],
                 "exact_copy": {"headline": "Reclaim your time"}}]})
        seed = (await press(db))[0]["seed_content"]
        assert "a tidy desk" in seed and "a beach" not in seed and seed.endswith("Headline: Reclaim your time")
    run(t, DRAFT)


def test_a_carousel_gets_one_image_per_slide():
    async def t(db):
        assert [j["slide_index"] for j in await press(db)] == [0, 1]
    run(t, {**DRAFT, "post_type": "carousel", "has_image": False,
            "slides": [{"headline": "A", "image_url": None}, {"headline": "B", "image_url": None}]})


@pytest.mark.parametrize("change", [
    {"image_url": "https://x/a.png"}, {"has_image": True}, {"video_url": "https://x/v.mp4"},
    {"status": "published"}, {"content_source": "user_uploaded"}, {"has_image": True, "image_failed": True},
    {"post_type": "carousel", "slides": [{"image_url": "https://x/1.png"}, {"image_url": None}]}])
def test_only_a_text_only_draft_qualifies(change):
    async def t(db):
        await refused(db, 409)
    run(t, {**DRAFT, **change})


def test_someone_elses_draft_is_not_found():
    async def t(db):
        await refused(db, 404, ctx={"user_id": "u2", "brand_id": "brnd_personal_u2"})
        assert "has_image" not in await db["content_drafts"].find_one({"id": "d1"})
    run(t, DRAFT)


def test_a_failure_before_it_starts_never_leaves_the_draft_waiting():
    async def t(db):
        with pytest.raises(RuntimeError):
            await press(db, fail=True)
        assert (await db["content_drafts"].find_one({"id": "d1"}))["image_failed"] is True
    run(t, DRAFT)


def test_an_old_draft_whose_image_is_lost_is_still_marked_failed():
    now = datetime.utcnow()

    async def t(db):
        assert (await mark_stuck_images(db, now=now))["drafts"] == 1
    run(t, {**DRAFT, "has_image": True, "image_url": None, "created_at": now - timedelta(days=30),
            "updated_at": now - timedelta(minutes=20), "image_requested_at": now - timedelta(minutes=20)})
