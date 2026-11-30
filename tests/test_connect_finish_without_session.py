"""
Connecting Facebook or Instagram finishes even when Meta sends the person back into a
browser where they aren't signed in to Uri Social (Facebook's own in-app browser, after
the sign-in handed off to the Facebook app). Live 2026-11-30: two clients were shown the
login page and the connection was lost.

The signed-in app takes a ticket before leaving; it rides in the OAuth state; the
callback stores whose Pages these are; the return page finishes without a session.
"""
import asyncio
import urllib.parse
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException

from app.agents.social_media_manager.routers import complete_social_manager as R


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


class Coll:
    def __init__(self):
        self.docs = []

    async def insert_one(self, doc):
        self.docs.append(dict(doc))

    async def find_one(self, query, projection=None):
        return next((d for d in self.docs if all(d.get(k) == v for k, v in query.items())), None)

    async def update_one(self, query, update, upsert=False):
        d = await self.find_one(query)
        if d is None:
            if not upsert:
                return
            d = dict(query)
            self.docs.append(d)
        d.update(update.get("$set", {}))
        for k in update.get("$unset", {}):
            d.pop(k, None)

    async def delete_one(self, query):
        d = await self.find_one(query)
        if d:
            self.docs.remove(d)


class Db:
    def __init__(self):
        self.c = {}

    def __getitem__(self, name):
        return self.c.setdefault(name, Coll())


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    from app.models.brand_account import BrandAccount
    monkeypatch.setattr(BrandAccount, "personal_brand_id", staticmethod(lambda uid: f"personal_{uid}"))
    monkeypatch.setattr(R.settings, "META_APP_ID", "app", raising=False)
    linked = []

    async def link(db, user_id, brand_id):
        linked.append((user_id, brand_id))
    import app.agents.inbox.channels as channels
    monkeypatch.setattr(channels, "link_workspace_channels", link)
    return linked


def _state(resp):
    q = urllib.parse.parse_qs(urllib.parse.urlparse(resp.headers["location"]).query)
    return q["state"][0]


def _ticket(db, platform="facebook", brand="brand_client"):
    out = _run(R.create_connect_intent({"platform": platform}, db=db, ctx={"user_id": "u1", "brand_id": brand}))
    return out["responseData"]["intent"]


def test_the_ticket_rides_in_the_state_and_survives_a_rerequest():
    db = Db()
    t = _ticket(db)
    state = _state(_run(R.facebook_direct_initiate(source="settings", rerequest=1, intent=t)))
    assert state == f"settings~{t}|rerequested"
    assert R._split_ticket(state[: -len("|rerequested")]) == ("settings", t)
    assert _state(_run(R.instagram_direct_initiate(source="inbox", intent=t))) == f"inbox~{t}"
    # no ticket (an older open tab): the state is exactly as before
    assert _state(_run(R.facebook_direct_initiate(source="inbox", rerequest=0, intent=None))) == "inbox"
    assert R._split_ticket("inbox") == ("inbox", None)


def test_a_ticket_names_its_owner_only_while_fresh_and_for_its_platform():
    db = Db()
    t = _ticket(db)
    assert _run(R._ticket_owner(db, t, "facebook")) == {"user_id": "u1", "brand_id": "brand_client"}
    assert _run(R._ticket_owner(db, t, "instagram")) is None
    assert _run(R._ticket_owner(db, None, "facebook")) is None
    db["connect_intents"].docs[0]["created_at"] = datetime.utcnow() - timedelta(minutes=31)
    assert _run(R._ticket_owner(db, t, "facebook")) is None


def _pending(db, owner):
    db["pending_facebook_connections"].docs.append({
        "token": "pt", "owner": owner, "created_at": datetime.utcnow(),
        "pages": [{"page_id": "p1", "page_name": "Cafe", "page_access_token": "tok1"},
                  {"page_id": "p2", "page_name": "Other", "page_access_token": "tok2"}],
    })


def test_the_return_page_finishes_a_facebook_connect_with_no_session(_env):
    db = Db()
    _pending(db, {"user_id": "u1", "brand_id": "brand_client"})
    out = _run(R.facebook_direct_finish({"token": "pt", "page_ids": ["p1"]}, db=db))
    assert out["responseData"]["connected"] == [{"page_id": "p1", "page_name": "Cafe"}]
    conn = db["social_connections"].docs[0]
    assert conn["user_id"] == "u1" and conn["brand_id"] == "brand_client" and conn["connection_status"] == "active"
    assert _env == [("u1", "brand_client")]   # the inbox is subscribed too, as the app would have
    # the unpicked Page stays for a later pick
    assert [p["page_id"] for p in db["pending_facebook_connections"].docs[0]["pages"]] == ["p2"]


def test_without_a_ticket_the_return_page_cannot_finish():
    db = Db()
    _pending(db, None)
    with pytest.raises(HTTPException) as e:
        _run(R.facebook_direct_finish({"token": "pt", "page_ids": ["p1"]}, db=db))
    assert e.value.status_code == 401
    assert db["social_connections"].docs == []


def test_a_signed_in_finish_must_be_the_ticket_owner():
    db = Db()
    _pending(db, {"user_id": "u1", "brand_id": "brand_client"})
    with pytest.raises(HTTPException) as e:
        _run(R.facebook_direct_finalize_pending({"token": "pt", "page_ids": ["p1"]}, db=db,
                                                ctx={"user_id": "someone_else", "brand_id": None}))
    assert e.value.status_code == 403
    out = _run(R.facebook_direct_finalize_pending({"token": "pt", "page_ids": ["p1"]}, db=db,
                                                  ctx={"user_id": "u1", "brand_id": "personal_u1"}))
    assert out["responseData"]["total"] == 1
    assert "brand_id" not in db["social_connections"].docs[0]   # personal brand: unstamped, as before


def test_the_return_page_finishes_an_instagram_pick_with_no_session():
    db = Db()
    db["pending_instagram_connections"].docs.append({
        "token": "it", "owner": {"user_id": "u1", "brand_id": "personal_u1"}, "created_at": datetime.utcnow(),
        "candidates": [{"ig_user_id": "ig1", "page_id": "p1", "page_access_token": "t", "username": "cafe"}],
    })
    out = _run(R.instagram_direct_finish({"token": "it", "ig_user_ids": ["ig1"]}, db=db))
    assert out["responseData"]["connected"] == [{"ig_user_id": "ig1", "username": "cafe"}]
    conn = db["social_connections"].docs[0]
    assert conn["user_id"] == "u1" and conn["connection_status"] == "active" and "brand_id" not in conn
    assert db["pending_instagram_connections"].docs == []


# ── Facebook Ads connect: the same ticket, its own pick and finalize ──────────────────

def test_the_ads_ticket_survives_the_rerequest_bounce():
    db = Db()
    t = _ticket(db, platform="facebook_ads")
    state = _state(_run(R.facebook_ads_initiate(source="settings|rr", rerequest=1, intent=t)))
    assert state == f"settings|rr~{t}"
    source, intent = R._split_ticket(state)
    assert source == "settings|rr" and intent == t   # the |rr marker still reads after the ticket comes off


def _ads_pending(db, owner):
    db["pending_fb_ads_pages"].docs.append({
        "token": "at", "owner": owner, "long_token": "lt", "created_at": datetime.utcnow(),
        "pages": [{"id": "p1", "name": "Cafe", "access_token": "tok1"}, {"id": "p2", "name": "Other", "access_token": "tok2"}],
    })


def test_the_return_page_finishes_an_ads_pick_with_no_session(monkeypatch):
    db = Db()
    _ads_pending(db, {"user_id": "u1", "brand_id": "brand_client"})
    calls = []

    async def connect_page(db_, page, long_token):
        calls.append(("connect", page["id"], long_token))
        return {"page_id": page["id"], "page_name": page["name"]}

    async def finalize(db_, page_id, user_id, brand_id):
        calls.append(("finalize", page_id, user_id, brand_id))

    monkeypatch.setattr(R, "_connect_ads_page", connect_page)
    monkeypatch.setattr(R, "_finalize_ads_connection", finalize)

    choices = _run(R.facebook_ads_choices("at", db=db))
    assert [p["id"] for p in choices["pages"]] == ["p1", "p2"] and "access_token" not in choices["pages"][0]
    out = _run(R.facebook_ads_finish(R.FacebookAdsPickBody(token="at", page_id="p1"), db=db))
    assert out == {"fb_page_id": "p1", "page_name": "Cafe"}
    assert calls == [("connect", "p1", "lt"), ("finalize", "p1", "u1", "brand_client")]
    assert db["pending_fb_ads_pages"].docs == []


def test_an_ads_pick_without_a_ticket_or_by_someone_else_is_refused():
    db = Db()
    _ads_pending(db, None)
    with pytest.raises(HTTPException) as e:
        _run(R.facebook_ads_choices("at", db=db))
    assert e.value.status_code == 401
    with pytest.raises(HTTPException) as e:
        _run(R.facebook_ads_finish(R.FacebookAdsPickBody(token="at", page_id="p1"), db=db))
    assert e.value.status_code == 401

    db = Db()
    _ads_pending(db, {"user_id": "u1", "brand_id": None})
    with pytest.raises(HTTPException) as e:
        _run(R.facebook_ads_pick_page(R.FacebookAdsPickBody(token="at", page_id="p1"), db=db,
                                      ctx={"user_id": "intruder", "brand_id": None}))
    assert e.value.status_code == 403
