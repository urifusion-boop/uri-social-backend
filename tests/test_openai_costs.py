"""The OpenAI Costs API puller: cross-project billed spend for the admin page.
HTTP is mocked; no real network or admin key is used."""
import asyncio

import httpx

from app.core import openai_costs
from app.core.config import settings


def _set(name, value):
    object.__setattr__(settings, name, value)


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def test_unavailable_without_admin_key():
    _set("OPENAI_ADMIN_KEY", "")
    openai_costs._CACHE.clear()
    out = _run(openai_costs.fetch_costs(30))
    assert out["available"] is False and out["reason"] == "no_admin_key"
    assert out["total"] == 0.0 and out["by_project"] == []
    assert openai_costs.is_available() is False


def test_aggregates_by_project_and_day(monkeypatch):
    _set("OPENAI_ADMIN_KEY", "sk-admin-test")
    openai_costs._CACHE.clear()
    openai_costs._PROJECTS_CACHE.update(at=0.0, names={})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/projects"):
            return httpx.Response(200, json={"object": "list", "has_more": False, "last_id": "proj_img",
                "data": [{"id": "proj_img", "name": "urisocial-image-prod"},
                         {"id": "proj_ship", "name": "shiplog-prod"}]})
        # costs: two days, three rows across two projects
        return httpx.Response(200, json={"object": "page", "has_more": False, "next_page": None, "data": [
            {"object": "bucket", "start_time": 1_700_000_000, "results": [
                {"amount": {"value": 1.50, "currency": "usd"}, "project_id": "proj_img"},
                {"amount": {"value": 0.50, "currency": "usd"}, "project_id": "proj_ship"}]},
            {"object": "bucket", "start_time": 1_700_086_400, "results": [
                {"amount": {"value": 2.00, "currency": "usd"}, "project_id": "proj_img"}]},
        ]})

    transport = httpx.MockTransport(handler)
    _real = httpx.AsyncClient
    monkeypatch.setattr(openai_costs.httpx, "AsyncClient",
                        lambda *a, **k: _real(transport=transport))

    out = _run(openai_costs.fetch_costs(7))
    assert out["available"] is True
    assert out["total"] == 4.0
    top = out["by_project"][0]
    assert top["project_id"] == "proj_img" and top["name"] == "urisocial-image-prod" and top["cost"] == 3.5
    ship = next(p for p in out["by_project"] if p["project_id"] == "proj_ship")
    assert ship["name"] == "shiplog-prod" and ship["cost"] == 0.5
    assert len(out["by_day"]) == 2 and sum(d["cost"] for d in out["by_day"]) == 4.0
    _set("OPENAI_ADMIN_KEY", "")


def test_openai_error_degrades_gracefully(monkeypatch):
    _set("OPENAI_ADMIN_KEY", "sk-admin-test")
    openai_costs._CACHE.clear()
    transport = httpx.MockTransport(lambda r: httpx.Response(401, text="bad key"))
    _real = httpx.AsyncClient
    monkeypatch.setattr(openai_costs.httpx, "AsyncClient",
                        lambda *a, **k: _real(transport=transport))
    out = _run(openai_costs.fetch_costs(30))
    assert out["available"] is True and "401" in out["error"] and out["total"] == 0.0
    _set("OPENAI_ADMIN_KEY", "")
