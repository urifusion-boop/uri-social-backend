"""Admin "Give Onebox plan": start an AI inbox plan without a payment (live 2026-12-03: the Uri
test workspace's trial expired while its ad was running and the only way back was a real card)."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

from app.agents.inbox import onebox
from app.routers import admin_router

from bson import ObjectId

USER = "u-1"                       # users.userId: what workspaces are keyed by
USER_DOC_ID = str(ObjectId())      # users._id: what the admin pages pass
WS = f"brnd_personal_{USER}"


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def _expired_trial(db):
    start = datetime.now(timezone.utc) - timedelta(days=15)
    _run(db[onebox.SUBSCRIPTIONS].insert_one(onebox._fresh(
        WS, kind="expired", plan_id="trial", name="Free trial", allowance=100,
        start=start, end=start + timedelta(days=14))))


STARTER = {"plan_id": "starter", "name": "Starter", "price_ngn": 9900, "conversations": 300}


def test_a_grant_turns_an_expired_trial_into_a_running_plan_the_ai_may_use():
    db = AsyncMongoMockClient()["t_grant"]
    _expired_trial(db)
    conv = {"_id": "c1", "workspace_id": WS}
    assert _run(onebox.authorize(db, WS, conv, reserve=False)).code == "no_subscription"

    sub = _run(onebox.grant_plan(db, WS, STARTER, 30, granted_by="admin@uri.test", reason="test account"))
    assert sub["status"] == "active" and sub["plan_id"] == "starter" and sub["allowance"] == 300
    assert sub["granted_by"] == "admin@uri.test" and sub["used"] == 0
    end = onebox._aware(sub["period_end"])
    assert timedelta(days=29, hours=23) < end - datetime.now(timezone.utc) <= timedelta(days=30)
    assert _run(onebox.authorize(db, WS, conv, reserve=False)).allowed

    log = _run(db[onebox.GRANTS].find_one({"workspace_id": WS}))
    assert log["action"] == "grant" and log["by"] == "admin@uri.test" and log["replaced"]["status"] == "expired"


def test_a_paid_period_after_a_grant_is_not_marked_as_granted():
    db = AsyncMongoMockClient()["t_grant_paid"]
    _run(onebox.grant_plan(db, WS, STARTER, 1, granted_by="admin@uri.test"))
    _run(db[onebox.SUBSCRIPTIONS].update_one({"workspace_id": WS}, {"$set": {
        "period_end": datetime.now(timezone.utc) - timedelta(minutes=1)}}))
    sub = _run(onebox.activate_plan(db, WS, STARTER))
    assert sub["status"] == "active" and sub["granted_by"] == ""


def test_ending_a_plan_stops_the_ai_and_is_logged():
    db = AsyncMongoMockClient()["t_grant_end"]
    _run(onebox.grant_plan(db, WS, STARTER, 30, granted_by="admin@uri.test"))
    sub = _run(onebox.end_plan(db, WS, ended_by="admin@uri.test", reason="wrong workspace"))
    assert sub["status"] == "expired"
    assert _run(onebox.authorize(db, WS, {"_id": "c1"}, reserve=False)).code == "no_subscription"
    assert _run(db[onebox.GRANTS].count_documents({"workspace_id": WS, "action": "end"})) == 1


def test_days_are_bounded():
    db = AsyncMongoMockClient()["t_grant_days"]
    with pytest.raises(ValueError):
        _run(onebox.grant_plan(db, WS, STARTER, 0, granted_by="a"))


@pytest.fixture()
def admin_api(monkeypatch):
    db = AsyncMongoMockClient()["t_admin_onebox"]
    _run(db["brand_accounts"].insert_one({"brand_id": "brnd_agency_1", "name": "Acme", "owner_user_id": USER}))
    _run(db["users"].insert_one({"_id": ObjectId(USER_DOC_ID), "userId": USER, "email": "uri@test"}))
    app = FastAPI()
    app.include_router(admin_router.router)
    app.dependency_overrides[admin_router.get_db] = lambda: db
    app.dependency_overrides[admin_router.verify_admin] = lambda: {"claims": {"email": "admin@uri.test"}}
    with TestClient(app) as c:
        c.db = db
        yield c


def _prefix():
    return admin_router.router.prefix


def test_admin_sees_each_workspace_and_can_grant_and_end(admin_api):
    _expired_trial(admin_api.db)
    res = admin_api.get(f"{_prefix()}/users/{USER_DOC_ID}/onebox").json()
    assert [w["workspace_id"] for w in res["workspaces"]] == [WS, "brnd_agency_1"]
    assert res["workspaces"][0]["plan"]["status"] == "expired" and res["workspaces"][1]["plan"] is None
    assert {p["plan_id"] for p in res["plans"]} >= {"starter", "growth", "business"}

    r = admin_api.post(f"{_prefix()}/users/{USER_DOC_ID}/onebox/grant", json={"plan_id": "starter", "duration_days": 30})
    assert r.status_code == 200 and r.json()["status"] == "active" and r.json()["workspace_id"] == WS
    r = admin_api.post(f"{_prefix()}/users/{USER_DOC_ID}/onebox/end", json={"reason": "undo"})
    assert r.status_code == 200 and r.json()["status"] == "expired"


def test_a_workspace_the_user_does_not_own_is_refused(admin_api):
    r = admin_api.post(f"{_prefix()}/users/{USER_DOC_ID}/onebox/grant",
                    json={"plan_id": "starter", "duration_days": 30, "workspace_id": "brnd_someone_else"})
    assert r.status_code == 404


def test_an_unknown_plan_is_refused(admin_api):
    r = admin_api.post(f"{_prefix()}/users/{USER_DOC_ID}/onebox/grant", json={"plan_id": "platinum", "duration_days": 30})
    assert r.status_code == 404


def test_non_admins_are_refused():
    app = FastAPI()
    app.include_router(admin_router.router)
    with TestClient(app) as c:
        r = c.post(f"{_prefix()}/users/{USER_DOC_ID}/onebox/grant", json={"plan_id": "starter", "duration_days": 30})
        assert r.status_code in (401, 403)


def test_the_admin_pages_users_id_reaches_the_real_workspace(admin_api):
    _expired_trial(admin_api.db)
    r = admin_api.post(f"{_prefix()}/users/{USER_DOC_ID}/onebox/grant", json={"plan_id": "starter", "duration_days": 30})
    assert r.json()["workspace_id"] == WS
    sub = _run(admin_api.db[onebox.SUBSCRIPTIONS].find_one({"workspace_id": WS}))
    assert sub["status"] == "active"
    assert _run(admin_api.db[onebox.SUBSCRIPTIONS].count_documents({})) == 1     # no phantom workspace
