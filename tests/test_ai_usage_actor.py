"""The admin recent-calls table resolves a human 'who' for every row: the signed-in
user, else the business (shop) behind an automated webhook-driven call, else a plain
automated/background label. See app/routers/admin_ai_usage_router.py."""
import pytest

from app.routers.admin_ai_usage_router import _actor, _business_names


def test_actor_prefers_signed_in_user():
    assert _actor({"user_email": "a@shop.com", "workspace_id": "w1"}, {"w1": "Shop"}) == (
        "a@shop.com", "user")


def test_actor_uses_business_name_when_no_user():
    assert _actor({"workspace_id": "w1"}, {"w1": "Docerity"}) == ("Docerity", "business")


def test_actor_business_without_name_falls_back_to_label():
    assert _actor({"workspace_id": "w9"}, {}) == ("Business", "business")


def test_actor_system_when_no_user_or_workspace():
    assert _actor({}, {}) == ("Automated", "system")


class _Cursor:
    def __init__(self, rows):
        self._rows = rows

    def __aiter__(self):
        async def gen():
            for r in self._rows:
                yield r
        return gen()


class _Coll:
    def __init__(self, rows):
        self._rows = rows
        self.queries = []

    def find(self, q, _proj=None):
        self.queries.append(q)
        if "brand_id" in q:
            ids = q["brand_id"]["$in"]
            return _Cursor([r for r in self._rows if r.get("brand_id") in ids])
        uids = q["user_id"]["$in"]
        return _Cursor([r for r in self._rows if r.get("user_id") in uids])


class _DB:
    def __init__(self, rows):
        self._coll = _Coll(rows)

    def __getitem__(self, _name):
        return self._coll


@pytest.mark.asyncio
async def test_business_names_resolves_direct_and_personal():
    db = _DB([
        {"brand_id": "w1", "brand_name": "Docerity"},
        {"user_id": "u42", "brand_name": "Patience Fabrics"},
    ])
    names = await _business_names(db, {"w1", "brnd_personal_u42", "w_missing"})
    assert names["w1"] == "Docerity"
    assert names["brnd_personal_u42"] == "Patience Fabrics"
    assert "w_missing" not in names


@pytest.mark.asyncio
async def test_business_names_empty_set_makes_no_query():
    db = _DB([])
    assert await _business_names(db, set()) == {}
    assert db._coll.queries == []


# ── window + daily zero-fill (the "Today" range and the spend-over-time chart) ──
from datetime import datetime, timedelta, timezone
from app.routers.admin_ai_usage_router import _window, _fill_days


def test_window_today_is_midnight_west_africa_time():
    # "Today" follows the Nigerian calendar day (WAT, UTC+1): midnight WAT == 23:00 UTC the day before.
    from app.routers.admin_ai_usage_router import WAT
    w = _window(30, today=True)
    wat = w.astimezone(WAT)
    assert (wat.hour, wat.minute, wat.second, wat.microsecond) == (0, 0, 0, 0)
    assert wat.date() == datetime.now(WAT).date()


def test_window_days_looks_back():
    w = _window(7, today=False)
    delta = datetime.now(timezone.utc) - w
    assert 6 <= delta.days <= 7


def test_fill_days_zero_fills_the_whole_range():
    start = datetime.now(timezone.utc) - timedelta(days=4)
    today_key = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    rows = [{"_id": today_key, "calls": 3, "cost": 1.5}]
    out = _fill_days(rows, start)
    # 4 days ago through today inclusive = 5 entries, all days present, empty ones zeroed
    assert len(out) == 5
    assert out[-1] == {"day": today_key, "calls": 3, "cost": 1.5}
    assert all(set(e) == {"day", "calls", "cost"} for e in out)
    assert out[0]["cost"] == 0 and out[0]["calls"] == 0


# ── image calls are re-keyed to the image project ─────────────────────────────
from app.core import ai_models
from app.core.config import settings


def test_image_calls_routed_to_image_key(monkeypatch):
    monkeypatch.setattr(settings, "OPENAI_KEY_IMAGE", "sk-image-proj")
    out = ai_models._adapt_image({"model": "gpt-image-1", "prompt": "x"}, edit=False)
    assert out["extra_headers"]["Authorization"] == "Bearer sk-image-proj"


def test_image_routing_keeps_caller_auth_if_present(monkeypatch):
    monkeypatch.setattr(settings, "OPENAI_KEY_IMAGE", "sk-image-proj")
    out = ai_models._adapt_image(
        {"model": "gpt-image-1", "prompt": "x", "extra_headers": {"Authorization": "Bearer caller"}},
        edit=False,
    )
    assert out["extra_headers"]["Authorization"] == "Bearer caller"


def test_context_executor_propagates_into_worker_threads():
    """A sync call run via the default executor must see the context the caller set — this is what makes
    scheduled OpenAI calls attribute to a business instead of showing as 'Automated / System'."""
    import asyncio
    from app.core import ai_usage

    async def run():
        ai_usage.install_context_executor()
        ai_usage.set_context(user_id="U9", workspace_id="brnd_x", feature="content")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, lambda: (ai_usage.ctx_user_id.get(), ai_usage.ctx_workspace.get(), ai_usage.ctx_feature.get())
        )

    assert asyncio.run(run()) == ("U9", "brnd_x", "content")


def test_hours_fold_into_west_africa_days():
    """A call at 23:30 UTC belongs to the NEXT day in West Africa Time; one at 10:00 UTC stays same-day."""
    from app.routers.admin_ai_usage_router import _hours_to_wat_days
    rows = [
        {"_id": "2026-12-31T23", "calls": 1, "cost": 1.0},   # WAT 2027-01-01 00:30
        {"_id": "2026-12-31T10", "calls": 2, "cost": 2.0},   # WAT 2026-12-31 11:00
        {"_id": "2026-12-31T22", "calls": 3, "cost": 0.5},   # WAT 2026-12-31 23:00
    ]
    out = {d["_id"]: d for d in _hours_to_wat_days(rows)}
    assert out["2026-12-31"]["calls"] == 5 and abs(out["2026-12-31"]["cost"] - 2.5) < 1e-9
    assert out["2027-01-01"]["calls"] == 1
