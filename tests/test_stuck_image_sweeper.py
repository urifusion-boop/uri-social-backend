"""Drafts whose image job died with its worker must not show "Generating image..." forever.

Prod, 7 Dec 2026: a uvicorn worker was killed seconds after starting six carousel
image jobs; both drafts' slides stayed pending with no way to recover.
"""
import asyncio
from datetime import datetime, timedelta

import pytest

mongomock_motor = pytest.importorskip("mongomock_motor")

from app.agents.social_media_manager.services.stuck_image_sweeper import (
    STUCK_IMAGE_MINUTES,
    mark_stuck_images,
)

NOW = datetime(2026, 12, 7, 10, 0, 0)
OLD = NOW - timedelta(minutes=STUCK_IMAGE_MINUTES + 1)
FRESH = NOW - timedelta(minutes=2)


def _slide(url=None, failed=False):
    return {"headline": "h", "body": "b", "image_url": url, "image_failed": failed}


def _draft(id_, **kw):
    d = {"id": id_, "has_image": True, "image_failed": False, "post_type": "feed",
         "image_url": None, "created_at": OLD, "updated_at": OLD}
    d.update(kw)
    return d


@pytest.fixture
def db():
    return mongomock_motor.AsyncMongoMockClient()["stuck_image_test"]


async def _get(db, id_):
    return await db["content_drafts"].find_one({"id": id_})


@pytest.mark.asyncio
async def test_carousel_with_every_slide_lost_is_marked_failed(db):
    await db["content_drafts"].insert_one(_draft("c1", post_type="carousel", slides=[_slide(), _slide(), _slide()]))
    result = await mark_stuck_images(db, now=NOW)
    d = await _get(db, "c1")
    assert result == {"drafts": 1, "slides": 3}
    assert [s["image_failed"] for s in d["slides"]] == [True, True, True]
    assert d["image_failed"] is True


@pytest.mark.asyncio
async def test_carousel_keeps_finished_slides_and_fails_only_missing_ones(db):
    await db["content_drafts"].insert_one(_draft(
        "c2", post_type="carousel", slides=[_slide("https://img/1.png"), _slide(), _slide()]))
    result = await mark_stuck_images(db, now=NOW)
    d = await _get(db, "c2")
    assert result == {"drafts": 1, "slides": 2}
    assert d["slides"][0] == _slide("https://img/1.png")
    assert [s["image_failed"] for s in d["slides"][1:]] == [True, True]
    # One slide has an image, so the draft as a whole isn't flagged.
    assert d["image_failed"] is False


@pytest.mark.asyncio
async def test_single_image_draft_lost_is_marked_failed(db):
    await db["content_drafts"].insert_one(_draft("f1"))
    assert await mark_stuck_images(db, now=NOW) == {"drafts": 1, "slides": 0}
    assert (await _get(db, "f1"))["image_failed"] is True


@pytest.mark.asyncio
async def test_still_generating_drafts_are_left_alone(db):
    await db["content_drafts"].insert_many([
        _draft("fresh-feed", updated_at=FRESH),
        _draft("fresh-carousel", post_type="carousel", slides=[_slide()], updated_at=FRESH),
    ])
    assert await mark_stuck_images(db, now=NOW) == {"drafts": 0, "slides": 0}
    assert (await _get(db, "fresh-feed"))["image_failed"] is False


@pytest.mark.asyncio
async def test_finished_text_only_video_and_old_drafts_are_untouched(db):
    await db["content_drafts"].insert_many([
        _draft("done", image_url="https://img/x.png"),
        _draft("text-only", has_image=False),
        _draft("video", video_url="https://vid/x.mp4"),
        _draft("ancient", created_at=NOW - timedelta(days=30), updated_at=NOW - timedelta(days=30)),
        _draft("done-carousel", post_type="carousel", slides=[_slide("https://img/1.png")]),
    ])
    assert await mark_stuck_images(db, now=NOW) == {"drafts": 0, "slides": 0}
    for id_ in ("done", "text-only", "video", "ancient"):
        assert (await _get(db, id_))["image_failed"] is False


@pytest.mark.asyncio
async def test_iso_string_timestamps_are_handled(db):
    await db["content_drafts"].insert_one(_draft("iso", created_at=OLD.isoformat(), updated_at=OLD.isoformat()))
    assert await mark_stuck_images(db, now=NOW) == {"drafts": 1, "slides": 0}


@pytest.mark.asyncio
async def test_running_twice_does_nothing_more(db):
    await db["content_drafts"].insert_one(_draft("c3", post_type="carousel", slides=[_slide(), _slide()]))
    assert await mark_stuck_images(db, now=NOW) == {"drafts": 1, "slides": 2}
    assert await mark_stuck_images(db, now=NOW) == {"drafts": 0, "slides": 0}


@pytest.mark.asyncio
async def test_image_generation_runs_at_most_the_configured_number_at_once():
    from app.agents.social_media_manager.routers import complete_social_manager as csm

    running = 0
    peak = 0

    @csm._limit_image_generation
    async def fake_job(i):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return i

    csm._image_gen_semaphore = None  # fresh semaphore for this event loop
    results = await asyncio.gather(*[fake_job(i) for i in range(6)])
    assert results == list(range(6))
    assert peak == csm._IMAGE_GEN_MAX_CONCURRENT == 2
    csm._image_gen_semaphore = None


def test_generate_image_bg_is_wrapped_by_the_limit():
    from app.agents.social_media_manager.routers import complete_social_manager as csm
    # functools.wraps keeps the original reachable; the call sites must hit the wrapper.
    assert hasattr(csm._generate_image_bg, "__wrapped__")
