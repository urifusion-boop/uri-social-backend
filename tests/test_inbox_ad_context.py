"""Onebox: what the ad behind a chat said, when Meta didn't send it with the message."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from bson import ObjectId

from app.agents.inbox import ad_context, agent
from app.agents.inbox.entities import CONVERSATIONS
from app.agents.jane_ads.adapters.meta import ad_copy

mongomock_motor = pytest.importorskip("mongomock_motor")


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def db():
    return mongomock_motor.AsyncMongoMockClient()["t"]


class Fetch:
    def __init__(self, said=""):
        self.said, self.calls = said, []

    async def __call__(self, ad_id, tokens, page_tokens, *, base):
        self.calls.append((ad_id, tokens, page_tokens))
        return self.said


async def seed(d, **extra):
    doc = {"workspace_id": "ws1", "source_ad_id": "ad_9", "source_ad_text": "", **extra}
    doc["_id"] = (await d[CONVERSATIONS].insert_one(doc)).inserted_id
    return doc


def test_words_meta_sent_win_and_nothing_is_looked_up(db):
    f = Fetch("never")
    conv = run(seed(db, source_ad_text="Ankara sale | 20% off"))
    assert run(ad_context.resolve(db, "ws1", conv, fetch=f)) == "Ankara sale | 20% off"
    assert f.calls == []


def test_no_ad_no_lookup(db):
    f = Fetch("never")
    assert run(ad_context.resolve(db, "ws1", {"source_ad_id": ""}, fetch=f)) == ""
    assert f.calls == []


def test_uri_launched_ad_uses_the_copy_saved_at_launch(db):
    run(db[ad_context.CAMPAIGNS].insert_one({"campaign_id": "c1", "ad_id": "ad_1", "ad_ids": ["ad_1", "ad_9"],
        "ad_copies": [{"ad_id": "ad_9", "headline": "Owambe ready", "text": "Ankara gowns from N25,000. Chat to order.",
                       "description": ""}]}))
    f = Fetch("never")
    conv = run(seed(db))
    said = run(ad_context.resolve(db, "ws1", conv, fetch=f))
    assert said == "Owambe ready | Ankara gowns from N25,000. Chat to order."
    assert f.calls == []
    stored = run(db[CONVERSATIONS].find_one({"_id": conv["_id"]}))
    assert stored["source_ad_text"] == said and stored["source_ad_text_from"] == "launch"


def test_uri_ad_without_saved_copy_asks_meta_with_uris_token(db, monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "META_ADS_ACCESS_TOKEN", "uri_tok")
    run(db[ad_context.CAMPAIGNS].insert_one({"campaign_id": "c1", "ad_id": "ad_9", "ad_ids": ["ad_9"]}))
    f = Fetch("Free delivery in Lagos this week")
    said = run(ad_context.resolve(db, "ws1", run(seed(db)), fetch=f))
    assert said == "Free delivery in Lagos this week"
    assert f.calls[0][1][0] == "uri_tok"


def test_business_run_ad_asks_meta_with_the_business_connection(db, monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "META_ADS_ACCESS_TOKEN", "uri_tok")
    run(db["social_connections"].insert_one({"platform": "facebook_ads", "connection_status": "active",
        "user_id": "u1", "brand_id": "brnd_personal_u1", "user_access_token": "biz_user",
        "page_access_token": "biz_page", "connected_at": datetime.now(timezone.utc)}))
    f = Fetch("Book a fitting today")
    conv = {**run(seed(db)), "workspace_id": "brnd_personal_u1"}
    said = run(ad_context.resolve(db, "brnd_personal_u1", conv, fetch=f))
    assert said == "Book a fitting today"
    ad_id, tokens, page_tokens = f.calls[0]
    assert tokens == ["biz_user", "biz_page", "uri_tok"]   # the business's own first; Uri's for hand-made ads
    assert page_tokens == ["biz_page"]


def test_hand_made_ad_in_uris_account_is_read_with_uris_token(db, monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "META_ADS_ACCESS_TOKEN", "uri_tok")
    f = Fetch("December Umrah packages")
    assert run(ad_context.resolve(db, "ws1", run(seed(db)), fetch=f)) == "December Umrah packages"
    assert f.calls[0][1] == ["uri_tok"]


def test_no_one_can_read_the_ad_means_no_wording_and_no_call(db, monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "META_ADS_ACCESS_TOKEN", "")
    f = Fetch("never")
    assert run(ad_context.resolve(db, "ws1", run(seed(db)), fetch=f)) == ""
    assert f.calls == []


def test_meta_is_asked_once_per_ad_then_remembered(db, monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "META_ADS_ACCESS_TOKEN", "uri_tok")
    run(db[ad_context.CAMPAIGNS].insert_one({"campaign_id": "c1", "ad_id": "ad_9", "ad_ids": ["ad_9"]}))
    f = Fetch("Free delivery")
    run(ad_context.resolve(db, "ws1", run(seed(db)), fetch=f))
    second = run(seed(db))                           # another customer from the same ad
    assert run(ad_context.resolve(db, "ws1", second, fetch=f)) == "Free delivery"
    assert len(f.calls) == 1


def test_nothing_found_is_retried_only_after_the_window(db, monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "META_ADS_ACCESS_TOKEN", "uri_tok")
    run(db[ad_context.CAMPAIGNS].insert_one({"campaign_id": "c1", "ad_id": "ad_9", "ad_ids": ["ad_9"]}))
    f = Fetch("")
    conv = run(seed(db))
    assert run(ad_context.resolve(db, "ws1", conv, fetch=f)) == ""
    assert run(ad_context.resolve(db, "ws1", conv, fetch=f)) == ""
    assert len(f.calls) == 1
    run(db[ad_context.CACHE].update_one({"ad_id": "ad_9"}, {"$set": {
        "checked_at": datetime.now(timezone.utc) - ad_context.RETRY_AFTER - timedelta(minutes=1)}}))
    f.said = "Back in stock"
    assert run(ad_context.resolve(db, "ws1", conv, fetch=f)) == "Back in stock"


def test_a_failing_lookup_never_stops_a_reply(db, monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "META_ADS_ACCESS_TOKEN", "uri_tok")
    run(db[ad_context.CAMPAIGNS].insert_one({"campaign_id": "c1", "ad_id": "ad_9", "ad_ids": ["ad_9"]}))

    async def boom(*a, **k):
        raise RuntimeError("Meta down")
    assert run(ad_context.resolve(db, "ws1", run(seed(db)), fetch=boom)) == ""


def test_words_of_reads_every_place_meta_puts_ad_copy():
    assert ad_context.words_of({"title": "Sale", "body": "20% off gowns"}) == "Sale | 20% off gowns"
    assert ad_context.words_of({"object_story_spec": {"link_data": {
        "name": "Owambe", "message": "Gowns from N25k", "description": "Lagos delivery"}}}) == \
        "Owambe | Gowns from N25k | Lagos delivery"
    assert ad_context.words_of({"object_story_spec": {"video_data": {"title": "Watch", "message": "New in"}}}) == \
        "Watch | New in"
    assert ad_context.words_of({"asset_feed_spec": {"bodies": [{"text": "Chat to order"}],
                                                    "titles": [{"text": "Ankara"}]}}) == "Ankara | Chat to order"
    # a link ad's domain-as-headline isn't shown as the ad's words
    assert ad_context.words_of({"object_story_spec": {"link_data": {
        "name": "api.whatsapp.com", "message": "December Umrah packages"}}}) == "December Umrah packages"
    # a headline already inside the text isn't repeated
    assert ad_context.words_of({"title": "Sale", "body": "Sale on all gowns"}) == "Sale on all gowns"
    assert ad_context.words_of({}) == ""


class Client:
    def __init__(self, answers):
        self.answers, self.asked = answers, []

    async def get(self, url, params):
        self.asked.append((url.rsplit("/", 1)[1], params["access_token"]))
        key = (url.rsplit("/", 1)[1], params["access_token"])
        return SimpleNamespace(json=lambda: self.answers.get(key, {"error": {"message": "no access"}}))


def test_from_meta_tries_each_token_and_reads_a_post_run_as_an_ad():
    c = Client({("ad_9", "biz_user"): {"creative": {"effective_object_story_id": "pg_1"}},
                ("pg_1", "biz_page"): {"message": "Our new Adire line is here"}})
    said = run(ad_context.from_meta("ad_9", ["bad", "biz_user"], ["biz_page"], base="https://g/v21.0", client=c))
    assert said == "Our new Adire line is here"
    assert c.asked[0] == ("ad_9", "bad")


def test_from_meta_gives_up_quietly_when_no_token_works():
    c = Client({})
    assert run(ad_context.from_meta("ad_9", ["a", "b"], [], base="https://g/v21.0", client=c)) == ""


def test_ad_copy_keeps_a_posts_caption_out_so_meta_supplies_it():
    made = SimpleNamespace(headline="Owambe", primary_text="Gowns from N25k. Chat to order.", existing_post=None)
    assert ad_copy("ad_1", made) == {"ad_id": "ad_1", "headline": "Owambe",
                                     "text": "Gowns from N25k. Chat to order.", "description": "Chat to order"}
    post = SimpleNamespace(headline="", primary_text="", existing_post={"platform": "facebook", "post_id": "1"})
    assert ad_copy("ad_2", post)["text"] == ""


def test_jane_is_told_what_the_ad_said(db, monkeypatch):
    run(db[ad_context.CAMPAIGNS].insert_one({"campaign_id": "c1", "ad_id": "ad_9", "ad_ids": ["ad_9"],
        "ad_copies": [{"ad_id": "ad_9", "headline": "", "text": "Ankara gowns from N25,000", "description": ""}]}))
    conv = run(seed(db))
    got = run(agent.gather(db, "ws1", "Hi, is this still available?", [], conv=conv))
    origin = next(s for s in got["sources"] if s["id"] == "ad:origin")
    assert 'The ad said: "Ankara gowns from N25,000"' in origin["text"]
