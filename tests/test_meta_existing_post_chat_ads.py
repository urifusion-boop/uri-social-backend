"""
An existing post run as an ad keeps the campaign's goal.

A chat ad's ad set is optimised for replies, and Meta refuses an ad that has no button
opening a chat ("Replies optimisation can only be used when ads are driving traffic to
Messenger", subcode 1815707). That was every existing post: the post went to Meta
bare. Now the post carries the campaign's own button; if Meta still won't run that
post, the same picture/video and caption run as a new ad with the same goal. The goal
the client chose is never swapped for another.
"""
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from app.agents.jane_ads.adapters.meta import MetaAdPlatformAdapter, MetaAPIError, plain_message
from app.agents.jane_ads.creative import creative_from_existing_post
from tests.test_jane_ads_meta_adapter import _auth, _no_named_geo_by_default, _plan, _run  # noqa: F401

REPLIES_REFUSED = {"error": {
    "message": "Invalid parameter", "code": 100, "error_subcode": 1815707,
    "error_user_title": "Replies optimisation can only be used when ads are driving traffic to Messenger",
    "error_user_msg": "You can only use replies optimisation when ads are driving traffic to Messenger.",
}}


class Coll:
    def __init__(self, db, name):
        self.db, self.name = db, name

    async def find_one(self, query, *a, **kw):
        if self.name == "social_connections":
            if query.get("platform") == "facebook_ads":
                return {"page_id": "pg123", "page_access_token": "page-tok"}
            return None
        cid = query.get("campaign_id")
        return self.db.records.get(cid)

    async def update_one(self, query, update, upsert=False):
        cid = query["campaign_id"]
        self.db.records.setdefault(cid, {}).update(update.get("$set", {}))


class Db:
    def __init__(self):
        self.records: dict = {}

    def __getitem__(self, name):
        return Coll(self, name)


class FakeMeta:
    """Answers by URL, records every call. `refuse_post_ad` refuses the ad that runs the
    post itself, the way Meta did for the chat ad."""

    def __init__(self, refuse_post_ad=False, ig_media_url="https://cdn/ig.mp4",
                 full_picture="https://scontent/fresh.jpg", pictures_ok=True):
        self.calls: list[tuple[str, str, dict]] = []
        self.refuse_post_ad = refuse_post_ad
        self.ig_media_url = ig_media_url
        self.full_picture = full_picture
        self.pictures_ok = pictures_ok
        self.creatives: dict[str, dict] = {}

    def _r(self, data, status=200, content=b"", kind="application/json"):
        class R:
            status_code = status
            headers = {"content-type": kind}

            def json(self_inner):
                return data
        R.content = content
        return R()

    async def post(self, url, params=None, json=None, **kw):
        self.calls.append(("POST", url, json or {}))
        if url.endswith("/campaigns"):
            return self._r({"id": "cmp_1"})
        if url.endswith("/adsets"):
            return self._r({"id": "adset_1"})
        if url.endswith("/adcreatives"):
            cid = f"cr_{len(self.creatives) + 1}"
            self.creatives[cid] = json
            return self._r({"id": cid})
        if url.endswith("/ads"):
            body = self.creatives[json["creative"]["creative_id"]]
            runs_post = "object_story_id" in body or "source_instagram_media_id" in body
            if runs_post and self.refuse_post_ad:
                return self._r(REPLIES_REFUSED)
            return self._r({"id": "ad_1"})
        raise AssertionError(url)

    async def get(self, url, params=None, **kw):
        self.calls.append(("GET", url, params or {}))
        if url.endswith("/pg123"):  # the Page's Instagram ids
            return self._r({"instagram_business_account": {"id": "ig1", "ig_id": "legacy1"}})
        if url.endswith("/ig_media_9"):
            return self._r({"media_url": self.ig_media_url})
        if url.endswith("/pg123_555"):  # the Facebook post's current picture
            return self._r({"full_picture": self.full_picture})
        if url.endswith(".jpg"):  # downloading a picture
            if not self.pictures_ok:
                return self._r({}, status=403, kind="text/html")
            return self._r({}, content=b"\xff\xd8jpeg:" + url.encode(), kind="image/jpeg")
        raise AssertionError(url)

    async def delete(self, url, params=None, **kw):
        self.calls.append(("DELETE", url, {}))
        return self._r({"success": True})


def launch(creative, meta: FakeMeta, uploads: list, stored: list | None = None):
    db = Db()
    adapter = MetaAdPlatformAdapter(db, ad_account_id="123", access_token="tok")

    async def fake_upload(url):
        uploads.append(url)
        return "vid_1", "https://cdn/thumb.jpg"

    async def fake_store(data, folder="", **kw):
        (stored if stored is not None else []).append(data)
        return f"https://uri-s3/{folder}/copy{len(stored or [])}.jpg"

    adapter._upload_video_to_meta = fake_upload
    with patch("httpx.AsyncClient") as MockClient, \
         patch("app.utils.s3_upload.upload_bytes", fake_store):
        MockClient.return_value.__aenter__.return_value = meta
        result = _run(adapter.launch_campaign(_plan(creative=creative), _auth()))
    return result, db


def creative_bodies(meta):
    return [body for method, url, body in meta.calls if method == "POST" and url.endswith("/adcreatives")]


def test_a_chat_ad_from_a_facebook_post_carries_the_whatsapp_button():
    post = creative_from_existing_post("facebook", "555", "https://cdn/post.jpg", "Fresh bread daily")
    meta, uploads = FakeMeta(), []
    result, _ = launch(post, meta, uploads)

    assert result.ad_ids == {"b1": "ad_1"}
    assert result.notes == []  # ran as published: nothing to explain
    adset = next(b for m, u, b in meta.calls if u.endswith("/adsets"))
    assert adset["optimization_goal"] == "CONVERSATIONS"  # still a chat ad
    [body] = creative_bodies(meta)
    assert body["object_story_id"] == "pg123_555"
    # The campaign's own button: the client chose WhatsApp, so WhatsApp only.
    assert body["call_to_action"] == {"type": "WHATSAPP_MESSAGE"}
    assert uploads == []


def test_when_meta_wont_run_the_post_the_same_content_runs_as_a_new_chat_ad():
    post = creative_from_existing_post("facebook", "555", "https://cdn/post.jpg", "Fresh bread daily")
    meta, uploads = FakeMeta(refuse_post_ad=True), []
    result, db = launch(post, meta, uploads)

    assert result.ad_ids == {"b1": "ad_1"}
    first, second = creative_bodies(meta)
    assert "object_story_id" in first
    # The refused creative is cleaned up, then the post's own picture and caption run
    # as a WhatsApp chat ad.
    assert any(m == "DELETE" and u.endswith("/cr_1") for m, u, _ in meta.calls)
    link = second["object_story_spec"]["link_data"]
    # Our own copy of the post's CURRENT picture, never the expiring CDN link.
    assert link["picture"].startswith("https://uri-s3/jane-ads/existing-posts/")
    assert link["message"] == "Fresh bread daily"
    assert link["call_to_action"] == {"type": "WHATSAPP_MESSAGE"}
    assert "asset_feed_spec" not in second
    record = db.records["cmp_1"]
    assert record["existing_posts_run_as_new_ads"] == [{"platform": "facebook", "post_id": "555"}]
    # The client is told, in the launch note, what ran and what it means.
    assert result.notes and "same goal" in result.notes[0] and "likes and comments" in result.notes[0]
    assert record["conversations_measurable"] is True


def test_an_instagram_video_post_falls_back_with_its_real_video_never_its_thumbnail():
    post = creative_from_existing_post("instagram", "ig_media_9", "https://cdn/thumb-only.jpg",
                                       "Watch this", is_video=True)
    meta, uploads = FakeMeta(refuse_post_ad=True), []
    result, _ = launch(post, meta, uploads)

    assert result.ad_ids == {"b1": "ad_1"}
    first, second = creative_bodies(meta)
    assert first["source_instagram_media_id"] == "ig_media_9"
    assert first["call_to_action"] == {"type": "WHATSAPP_MESSAGE"}
    # Only the fallback uploads, and it uploads the post's video, not the thumbnail.
    assert uploads == ["https://cdn/ig.mp4"]
    assert second["object_story_spec"]["video_data"]["video_id"] == "vid_1"


def test_a_video_post_whose_video_cant_be_fetched_says_what_to_do():
    post = creative_from_existing_post("instagram", "ig_media_9", "https://cdn/thumb-only.jpg",
                                       "Watch this", is_video=True)
    meta, uploads = FakeMeta(refuse_post_ad=True, ig_media_url=""), []
    with pytest.raises(ValueError, match="upload the video instead"):
        launch(post, meta, uploads)
    assert uploads == []


def test_an_instagram_post_without_a_linked_account_still_runs_as_a_chat_ad(monkeypatch):
    post = creative_from_existing_post("instagram", "ig_media_9", "https://cdn/p.jpg", "Hi")
    meta, uploads = FakeMeta(), []

    async def no_instagram(self, page_id):
        return {}

    monkeypatch.setattr(MetaAdPlatformAdapter, "_instagram_ids", no_instagram)
    result, db = launch(post, meta, uploads)
    assert result.ad_ids == {"b1": "ad_1"}
    [body] = creative_bodies(meta)
    assert body["object_story_spec"]["link_data"]["picture"].startswith("https://uri-s3/")
    assert db.records["cmp_1"]["existing_posts_run_as_new_ads"]


def test_plain_message_has_no_step_names_or_codes():
    e = MetaAPIError("ad creation: x (code=100, subcode=1815707)", code=100, subcode=1815707,
                     user_message="You can only use replies optimisation ...")
    assert plain_message(e) == ("Meta wouldn't run this ad because it had no button for starting a "
                                "chat, which an ad meant to start chats needs.")
    e = MetaAPIError("ad set creation: Budget too low (code=100, subcode=1885272)", code=100,
                     subcode=1885272, user_message="Your ad set budget must be more than NGN1,400.00")
    assert plain_message(e) == "Meta didn't accept the ad: Your ad set budget must be more than NGN1,400.00."
    e = MetaAPIError("ad creation: Invalid parameter (code=100, subcode=None)", code=100)
    msg = plain_message(e)
    assert "code" not in msg and "ad creation" not in msg


def test_the_launch_endpoint_shows_the_plain_message():
    from app.agents.jane_ads.router import _raise_http_for_meta_error
    e = MetaAPIError("ad creation: Replies optimisation ... (code=100, subcode=1815707)",
                     code=100, subcode=1815707, user_message="You can only use replies optimisation")
    with pytest.raises(HTTPException) as caught:
        _raise_http_for_meta_error(e)
    assert "subcode" not in caught.value.detail and "ad creation" not in caught.value.detail


# ── Live-reported 2026-11-30: a post run as a new ad came out with no image ──

def test_the_new_ad_runs_on_our_copy_of_the_posts_current_picture():
    post = creative_from_existing_post("facebook", "555", "https://cdn/expired.jpg", "Hi")
    meta, uploads, stored = FakeMeta(refuse_post_ad=True), [], []
    launch(post, meta, uploads, stored)
    # Fetched fresh from Meta and copied: the link saved with the plan is not used.
    assert stored == [b"\xff\xd8jpeg:https://scontent/fresh.jpg"]
    second = creative_bodies(meta)[1]
    assert second["object_story_spec"]["link_data"]["picture"].startswith("https://uri-s3/")


def test_the_saved_picture_is_used_when_meta_has_no_current_one():
    post = creative_from_existing_post("facebook", "555", "https://cdn/saved.jpg", "Hi")
    meta, uploads, stored = FakeMeta(refuse_post_ad=True, full_picture=""), [], []
    launch(post, meta, uploads, stored)
    assert stored == [b"\xff\xd8jpeg:https://cdn/saved.jpg"]


def test_a_post_whose_picture_cant_be_fetched_never_launches_without_one():
    post = creative_from_existing_post("facebook", "555", "https://cdn/gone.jpg", "Hi")
    meta, uploads = FakeMeta(refuse_post_ad=True, pictures_ok=False), []
    with pytest.raises(ValueError, match="upload the picture instead"):
        launch(post, meta, uploads)
    assert len(creative_bodies(meta)) == 1  # only the refused post itself
