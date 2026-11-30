"""
A video draft belongs to the brand it was made for. Saved without one, a video made for
an agency client never showed with that client's posts in the Library (it turned up at
the very bottom of the list), and posting it used the personal account's connections.
Now the brand is saved on the draft, the list is the active brand's, and posting uses
that brand's account — or one not tied to any brand, never another brand's.
"""
import asyncio

import pytest
from fastapi import HTTPException

from app.agents.social_media_manager.routers import complete_social_manager as R
from app.agents.social_media_manager.services import tiktok_direct_service as T


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def _matches(doc, query):
    for k, v in query.items():
        if k == "$or":
            if not any(_matches(doc, q) for q in v):
                return False
        elif isinstance(v, dict) and "$exists" in v:
            if (k in doc) != v["$exists"]:
                return False
        elif doc.get(k) != v:
            return False
    return True


class Cursor:
    def __init__(self, docs):
        self.docs = docs

    def sort(self, *a):
        return self

    async def to_list(self, length=None):
        return self.docs


class Coll:
    def __init__(self, docs):
        self.docs = docs

    async def insert_many(self, docs):
        self.docs.extend(docs)

    def find(self, query, projection=None):
        return Cursor([d for d in self.docs if _matches(d, query)])

    async def find_one(self, query, projection=None):
        return next((d for d in self.docs if _matches(d, query)), None)


class Db:
    def __init__(self, drafts=(), connections=()):
        self.c = {"content_drafts": Coll(list(drafts)), "social_connections": Coll(list(connections))}

    def __getitem__(self, name):
        return self.c[name]


CLIENT = {"user_id": "u1", "brand_id": "brand_client"}
PERSONAL = {"user_id": "u1", "brand_id": "personal_u1"}


@pytest.fixture(autouse=True)
def personal_brand_id(monkeypatch):
    from app.models.brand_account import BrandAccount
    monkeypatch.setattr(BrandAccount, "personal_brand_id", staticmethod(lambda uid: f"personal_{uid}"))


def _save(db, ctx):
    req = R.SaveVideoDraftRequest(merged_video_url="https://cdn/v.mp4", caption="hi", platforms=["instagram_reels"])
    return _run(R.save_video_draft(req, db=db, ctx=ctx))


def test_a_video_saved_in_a_client_brand_carries_that_brand():
    db = Db()
    _save(db, CLIENT)
    assert db["content_drafts"].docs[0]["brand_id"] == "brand_client"


def test_the_list_is_the_active_brands_videos():
    db = Db()
    _save(db, CLIENT)
    _save(db, PERSONAL)
    legacy = {"id": "old", "user_id": "u1", "media_type": "video"}   # saved before brands were stamped
    db["content_drafts"].docs.append(legacy)

    client = _run(R.list_video_drafts(db=db, ctx=CLIENT)).get("responseData")
    personal = _run(R.list_video_drafts(db=db, ctx=PERSONAL)).get("responseData")
    assert [d["brand_id"] for d in client] == ["brand_client"]
    assert {d.get("brand_id") for d in personal} == {"personal_u1", None}


IG = lambda bid, tok: {"user_id": "u1", "platform": "instagram", "page_access_token": tok, "ig_user_id": "ig", **(
    {"brand_id": bid} if bid else {})}


def test_brand_connection_prefers_the_brands_own_then_an_unbranded_one_never_another_brands():
    other = IG("brand_other", "other-tok")
    db = Db(connections=[other, IG("brand_client", "client-tok")])
    got = _run(R._brand_connection(db, "u1", "brand_client", {"platform": "instagram"}, {}))
    assert got["page_access_token"] == "client-tok"

    db = Db(connections=[other, IG(None, "plain-tok")])
    got = _run(R._brand_connection(db, "u1", "brand_client", {"platform": "instagram"}, {}))
    assert got["page_access_token"] == "plain-tok"

    db = Db(connections=[other])
    assert _run(R._brand_connection(db, "u1", "brand_client", {"platform": "instagram"}, {})) is None


def test_a_client_video_is_not_posted_with_another_brands_account(monkeypatch):
    draft = {"id": "d1", "user_id": "u1", "media_type": "video", "video_url": "https://cdn/v.mp4",
             "brand_id": "brand_client", "content": "hi"}
    db = Db(drafts=[draft], connections=[IG("brand_other", "other-tok")])
    req = R.PublishVideoDraftRequest(draft_id="d1", platform="instagram_reels")
    monkeypatch.setattr(R, "_get_user_id", lambda token: "u1")
    with pytest.raises(HTTPException) as e:
        _run(R.publish_video_draft(req, background_tasks=None, db=db, token={}))
    assert e.value.status_code == 400 and "Instagram" in e.value.detail


def test_tiktok_follows_the_brand():
    tk = lambda bid, via: {"user_id": "u1", "platform": "tiktok", "connected_via": via, "connection_status": "active",
                           "outstand_account_id": "oa", "brand_id": bid}
    db = Db(connections=[tk("brand_other", "tiktok_direct_oauth"), tk("brand_client", "outstand")])
    kind, conn = _run(T.resolve_tiktok_connection(db, "u1", "brand_client"))
    assert kind == "outstand" and conn["brand_id"] == "brand_client"
    kind, conn = _run(T.resolve_tiktok_connection(db, "u1"))   # no brand: as before
    assert kind == "direct"
