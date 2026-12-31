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
