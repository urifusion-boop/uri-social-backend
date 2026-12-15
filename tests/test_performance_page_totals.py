"""
The Performance page's numbers didn't add up: posts past the newest 200 were dropped, posts
nobody could read stats for were averaged in as zeros, one platform post could be counted for
two drafts, videos were labelled images, the best hour was UTC, and the format/topic panel
covered all time (and, for a personal brand, other brands). Uses an in-memory MongoDB and a
fake Graph API; no network.
"""
import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import httpx
import pytest

mongomock_motor = pytest.importorskip("mongomock_motor")

from app.agents.social_media_manager.routers import complete_social_manager as csm
from app.agents.social_media_manager.services import direct_analytics, tiktok_direct_service
from app.services.PerformanceAnalyticsService import PerformanceAnalyticsService

_RealAsyncClient = httpx.AsyncClient


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def fresh_db():
    return mongomock_motor.AsyncMongoMockClient()["performance_page_test"]


async def _to_list_with_limit(self, length=None):
    """The mock cursor ignores to_list(length=...); real MongoDB cuts the list there."""
    rows = list(self._AsyncCursor__cursor)
    return rows if length is None else rows[:length]


@pytest.fixture(autouse=True)
def real_list_limits(monkeypatch):
    cursor_type = type(fresh_db()["x"].find({}))
    monkeypatch.setattr(cursor_type, "to_list", _to_list_with_limit)


def draft(draft_id, platform="instagram", ago=timedelta(days=1), at=None, **extra):
    return {
        "id": draft_id, "user_id": "u1", "status": "published", "platform": platform,
        "content": "hello", "published_date": at or datetime.utcnow() - ago, **extra,
    }


def stats(draft_id, likes=0, impressions=0, comments=0):
    return {"draft_id": draft_id, "likes": likes, "comments": comments, "shares": 0,
            "impressions": impressions, "reach": impressions, "views": impressions}


async def performance(db, days=30, connected=("instagram",), graph=None, brand_id=None):
    """Call the endpoint with the given connected platforms and fake Graph API responses."""
    connections = {p: [{"id": f"{p}1", "username": "shop"}] for p in connected}

    def handler(request):
        for suffix, body in (graph or {}).items():
            if request.url.path.endswith(suffix):
                return httpx.Response(200, json=body)
        return httpx.Response(200, json={"error": {"message": "not found"}})

    def client(*args, **kwargs):
        return _RealAsyncClient(transport=httpx.MockTransport(handler))

    with patch.object(csm.SocialAccountService, "get_user_connections", new=AsyncMock(
            return_value={"status": True, "responseData": {"connections": connections}})), \
         patch.object(httpx, "AsyncClient", client), \
         patch.object(direct_analytics, "instagram_media_insights",
                      new=AsyncMock(return_value={"views": 100, "reach": 80, "saves": 0, "shares": 0})), \
         patch.object(direct_analytics, "facebook_post_insights",
                      new=AsyncMock(return_value={"views": 0, "reach": 0, "clicks": 0})):
        response = await csm.get_performance(days=days, db=db, ctx={"user_id": "u1", "brand_id": brand_id})
        await asyncio.sleep(0.05)  # let the stats write-back finish
    return response["responseData"]


def ig_connection():
    return {"user_id": "u1", "platform": "instagram", "page_access_token": "t", "ig_user_id": "ig1"}


def test_every_published_post_in_the_range_is_counted_not_just_the_newest_200():
    async def scenario():
        db = fresh_db()
        await db["content_drafts"].insert_many([draft(f"d{i}") for i in range(250)])
        return await performance(db)

    assert run(scenario())["total_published"] == 250


def test_posts_without_real_stats_are_counted_as_published_but_not_averaged():
    async def scenario():
        db = fresh_db()
        await db["content_drafts"].insert_many([draft("read"), draft("zeros"), draft("none")])
        await db["content_analytics"].insert_many([stats("read", likes=10, impressions=100), stats("zeros")])
        data = await performance(db)
        return data, await db["content_analytics"].count_documents({"draft_id": "none"})

    data, written_for_unread = run(scenario())
    assert data["total_published"] == 3
    assert data["summary"]["total_posts"] == 1
    assert data["summary"]["avg_engagement_rate"] == 10.0
    assert data["summary"]["rated_posts"] == 1
    assert data["by_platform"]["instagram"] == {**data["by_platform"]["instagram"], "posts": 1, "published": 3}
    assert [p["draft_id"] for p in data["top_posts"]] == ["read"]
    assert written_for_unread == 0


def test_one_instagram_post_is_never_counted_for_two_drafts():
    async def scenario():
        db = fresh_db()
        posted = datetime.utcnow() - timedelta(days=1)
        await db["social_connections"].insert_one(ig_connection())
        await db["content_drafts"].insert_many([
            draft("near", at=posted + timedelta(minutes=1)),
            draft("far", at=posted + timedelta(minutes=20)),
        ])
        # what the old code had already written back for the second draft
        await db["content_analytics"].insert_one(stats("far", likes=7, impressions=100))
        media = {"data": [{"id": "111111111111111", "timestamp": posted.isoformat() + "+0000",
                           "like_count": 7, "comments_count": 0}]}
        return await performance(db, graph={"/ig1/media": media})

    data = run(scenario())
    assert data["total_published"] == 2
    assert data["summary"]["total_posts"] == 1
    assert data["summary"]["total_likes"] == 7
    assert [p["draft_id"] for p in data["top_posts"]] == ["near"]


def test_two_records_of_the_same_post_count_once():
    async def scenario():
        db = fresh_db()
        await db["content_drafts"].insert_many([
            draft("a", platform_post_id="same"), draft("b", platform_post_id="same"),
        ])
        return await performance(db)

    assert run(scenario())["total_published"] == 1


def test_a_facebook_post_with_no_reach_has_no_engagement_rate():
    async def scenario():
        db = fresh_db()
        posted = datetime.utcnow() - timedelta(days=1)
        await db["social_connections"].insert_one(
            {"user_id": "u1", "platform": "facebook", "page_access_token": "t", "page_id": "p1"})
        await db["content_drafts"].insert_one(draft("f", platform="facebook", at=posted))
        posts = {"data": [{"id": "p1_1", "created_time": posted.isoformat() + "+0000",
                           "reactions": {"summary": {"total_count": 5}}}]}
        return await performance(db, connected=("facebook",), graph={"/p1/posts": posts})

    data = run(scenario())
    assert data["summary"]["total_likes"] == 5
    assert data["summary"]["rated_posts"] == 0
    assert data["top_posts"][0]["engagement_rate"] is None


def test_insights_use_the_same_range_and_brand_label_videos_and_show_lagos_time():
    async def scenario():
        db = fresh_db()
        posted = (datetime.utcnow() - timedelta(days=2)).replace(hour=17, minute=30)
        await db["content_drafts"].insert_many([
            draft("video", at=posted, has_image=True, media_type="video", video_url="v.mp4"),
            draft("old", ago=timedelta(days=60), has_image=True),
            draft("client", has_image=False, brand_id="agency-client"),
        ])
        await db["content_analytics"].insert_many([
            stats("video", likes=5, impressions=100),
            stats("old", likes=90, impressions=100),
            stats("client", likes=90, impressions=100),
        ])
        return await performance(db)

    data = run(scenario())
    assert data["total_published"] == 1
    assert data["insights"]["avg_engagement_by_format"] == {"video": 5.0}
    assert data["insights"]["best_posting_hour"] == 18


def test_best_hour_is_unknown_rather_than_invented_when_nothing_has_stats():
    async def scenario():
        db = fresh_db()
        await db["content_drafts"].insert_one(draft("d"))
        return await performance(db)

    assert run(scenario())["insights"]["best_posting_hour"] is None


def test_calendar_performance_keeps_a_personal_brand_apart_from_agency_brands():
    async def scenario():
        db = fresh_db()
        await db["content_drafts"].insert_many([draft("mine"), draft("client", brand_id="agency-client")])
        return await PerformanceAnalyticsService.get_user_performance("u1", db)

    assert run(scenario())["post_count"] == 1


def test_tiktok_videos_are_listed_back_to_the_start_of_the_range_not_just_the_latest_100():
    now = int(datetime.utcnow().timestamp())

    def handler(request):
        import json
        start = json.loads(request.content).get("cursor", 0)
        videos = [{"id": str(i), "create_time": now - i * 3600} for i in range(start, start + 20)]
        return httpx.Response(200, json={"data": {"videos": videos, "has_more": True, "cursor": start + 20},
                                         "error": {"code": "ok"}})

    def client(*args, **kwargs):
        return _RealAsyncClient(transport=httpx.MockTransport(handler))

    with patch.object(httpx, "AsyncClient", client):
        videos = run(tiktok_direct_service.list_videos("t", since=now - 150 * 3600))

    assert 151 <= len(videos) <= 180


def test_every_published_post_is_listed_so_a_platform_can_be_opened_and_checked():
    async def scenario():
        db = fresh_db()
        await db["content_drafts"].insert_many([
            draft("read", ago=timedelta(days=3)),
            draft("none", ago=timedelta(days=1)),
            draft("old-fb", platform="facebook", ago=timedelta(days=2)),
        ])
        await db["content_analytics"].insert_one(stats("read", likes=10, impressions=100))
        return await performance(db, connected=("instagram", "facebook"))

    data = run(scenario())
    posts = {p["draft_id"]: p for p in data["posts"]}
    assert set(posts) == {"read", "none", "old-fb"}
    assert posts["read"]["has_stats"] is True and posts["read"]["likes"] == 10
    assert posts["none"]["has_stats"] is False and posts["none"]["platform"] == "instagram"
    assert posts["old-fb"]["has_stats"] is False and posts["old-fb"]["platform"] == "facebook"
    # newest first, so the list reads like the platform's own feed
    assert [p["draft_id"] for p in data["posts"]] == ["none", "old-fb", "read"]
    # the per-platform "N published" matches the list
    assert data["by_platform"]["instagram"]["published"] == len([p for p in data["posts"] if p["platform"] == "instagram"])


def test_each_listed_post_says_which_account_row_it_is_counted_in():
    async def scenario():
        db = fresh_db()
        await db["content_drafts"].insert_many([draft("read"), draft("none", ago=timedelta(hours=2))])
        await db["content_analytics"].insert_one(stats("read", likes=4, impressions=50))
        return await performance(db)

    data = run(scenario())
    posts = {p["draft_id"]: p for p in data["posts"]}
    row = data["by_account"][0]
    assert posts["read"]["account_key"] == f"{row['platform']}:{row['account_id']}"
    assert row["posts"] == 1
    # a post nobody could read has no account to be counted under
    assert posts["none"].get("account_key") is None


def test_an_instagram_post_with_no_saved_picture_shows_the_one_instagram_has_and_links_to_it():
    async def scenario():
        db = fresh_db()
        posted = datetime.utcnow() - timedelta(days=1)
        await db["social_connections"].insert_one(ig_connection())
        await db["content_drafts"].insert_many([
            draft("bare", at=posted),
            draft("saved", at=posted - timedelta(hours=5), image_url="https://uri.example/own.png"),
        ])
        media = {"data": [
            {"id": "111111111111111", "timestamp": posted.isoformat() + "+0000", "like_count": 1,
             "comments_count": 0, "thumbnail_url": "https://ig.example/thumb.jpg",
             "media_url": "https://ig.example/full.mp4", "permalink": "https://instagram.com/p/abc/"},
            {"id": "222222222222222", "timestamp": (posted - timedelta(hours=5)).isoformat() + "+0000",
             "like_count": 2, "comments_count": 0, "media_url": "https://ig.example/other.jpg",
             "permalink": "https://instagram.com/p/def/"},
        ]}
        return await performance(db, graph={"/ig1/media": media})

    posts = {p["draft_id"]: p for p in run(scenario())["posts"]}
    assert posts["bare"]["image_url"] == "https://ig.example/thumb.jpg"
    assert posts["bare"]["post_url"] == "https://instagram.com/p/abc/"
    assert posts["saved"]["image_url"] == "https://uri.example/own.png"
