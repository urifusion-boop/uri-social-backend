"""Tests for the app-wide OpenAI usage audit log (app/core/ai_usage.py) and its
admin summary/recent endpoints."""
import asyncio
import queue
from datetime import datetime, timezone

from mongomock_motor import AsyncMongoMockClient

from app.core import ai_usage
from app.core.ai_usage import (
    _chat_cost, _embed_cost, _image_cost, _match, _wrap_sync, _wrap_async,
    _CHAT_PRICES, COLLECTION,
)
from app.middleware.ai_usage_context import _feature


def _run(coro):
    return asyncio.run(coro)


def _drain():
    rows = []
    while True:
        try:
            rows.append(ai_usage._queue.get_nowait())
        except queue.Empty:
            return rows


# ── pricing ──────────────────────────────────────────────────────────────────
def test_chat_cost_uses_input_and_output_rates():
    # gpt-4o = (2.5, 10.0) per 1M
    assert _chat_cost("gpt-4o", 1_000_000, 0) == 2.5
    assert _chat_cost("gpt-4o", 0, 1_000_000) == 10.0
    assert _chat_cost("gpt-4o", 1000, 500) == round((1000 * 2.5 + 500 * 10.0) / 1_000_000, 6)


def test_longest_prefix_wins_for_dated_and_mini_variants():
    # a dated variant still prices off its base
    assert _chat_cost("gpt-4o-2024-08-06", 1_000_000, 0) == 2.5
    # gpt-5-mini must not be priced as gpt-5
    assert _match(_CHAT_PRICES, "gpt-5-mini") == _CHAT_PRICES["gpt-5-mini"]
    assert _match(_CHAT_PRICES, "gpt-5-mini") != _CHAT_PRICES["gpt-5"]


def test_unknown_model_costs_zero_but_is_not_an_error():
    assert _chat_cost("some-future-model", 10, 10) == 0.0


def test_embedding_and_image_costs():
    assert _embed_cost("text-embedding-3-small", 1_000_000) == 0.02
    assert _image_cost("gpt-image-1", 3) == round(0.04 * 3, 6)


# ── feature labelling ────────────────────────────────────────────────────────
def test_feature_collapses_ids():
    assert _feature("/social-media/content/4f3c9ab2-1111-2222-3333/generate") == "social-media/content/:id/generate"
    assert _feature("/api/orders/123456/items") == "api/orders/:id/items"
    assert _feature("/") == "root"


# ── the wrappers record a row ────────────────────────────────────────────────
class _Usage:
    def __init__(self, i, o):
        self.prompt_tokens = i
        self.completion_tokens = o


class _Resp:
    def __init__(self, i, o):
        self.usage = _Usage(i, o)


class _Client:
    api_key = "sk-unit-test-key"


class _Resource:
    _client = _Client()


def test_sync_wrapper_records_tokens_and_cost():
    _drain()  # clear
    ai_usage.ctx_feature.set("unit/test")
    ai_usage.ctx_user_email.set("tester@example.com")

    def orig(self, **kwargs):
        return _Resp(200, 100)

    wrapped = _wrap_sync(orig, "chat")
    out = wrapped(_Resource(), model="gpt-4o", messages=[])
    assert isinstance(out, _Resp)

    rows = _drain()
    assert len(rows) == 1
    r = rows[0]
    assert r["kind"] == "chat" and r["ok"] is True
    assert r["model"] == "gpt-4o"
    assert r["input_tokens"] == 200 and r["output_tokens"] == 100
    assert r["estimated_cost_usd"] == _chat_cost("gpt-4o", 200, 100)
    assert r["feature"] == "unit/test"
    assert r["user_email"] == "tester@example.com"


def test_sync_wrapper_records_errors_and_reraises():
    _drain()

    def orig(self, **kwargs):
        raise RuntimeError("boom")

    wrapped = _wrap_sync(orig, "chat")
    raised = False
    try:
        wrapped(_Resource(), model="gpt-4o")
    except RuntimeError:
        raised = True
    assert raised
    rows = _drain()
    assert len(rows) == 1 and rows[0]["ok"] is False and "boom" in rows[0]["error"]


def test_async_wrapper_awaits_and_records():
    _drain()

    async def orig(self, **kwargs):
        return _Resp(10, 5)

    wrapped = _wrap_async(orig, "chat")
    out = _run(wrapped(_Resource(), model="gpt-4o-mini", messages=[]))
    assert isinstance(out, _Resp)
    rows = _drain()
    assert len(rows) == 1 and rows[0]["input_tokens"] == 10 and rows[0]["output_tokens"] == 5


# ── admin endpoints ──────────────────────────────────────────────────────────
def _seed(db):
    now = datetime.now(timezone.utc)
    docs = [
        {"at": now, "feature": "content/generate", "user_email": "a@x.com", "model": "gpt-4o",
         "kind": "chat", "input_tokens": 1000, "output_tokens": 500, "image_count": 0,
         "estimated_cost_usd": 0.0075, "ok": True},
        {"at": now, "feature": "content/generate", "user_email": "a@x.com", "model": "gpt-4o",
         "kind": "chat", "input_tokens": 2000, "output_tokens": 0, "image_count": 0,
         "estimated_cost_usd": 0.005, "ok": True},
        {"at": now, "feature": "ads/image", "user_email": "b@x.com", "model": "gpt-image-1",
         "kind": "image", "input_tokens": 0, "output_tokens": 0, "image_count": 2,
         "estimated_cost_usd": 0.08, "ok": True},
        {"at": now, "feature": "ads/image", "user_email": "b@x.com", "model": "gpt-image-1",
         "kind": "image", "input_tokens": 0, "output_tokens": 0, "image_count": 0,
         "estimated_cost_usd": 0.0, "ok": False, "error": "x"},
    ]
    _run(db[COLLECTION].insert_many(docs))


def test_summary_aggregates_totals_and_breakdowns():
    from app.routers.admin_ai_usage_router import summary
    db = AsyncMongoMockClient()["t"]
    _seed(db)
    out = _run(summary(days=30, _admin={}, db=db))
    assert out["totals"]["calls"] == 4
    assert out["totals"]["errors"] == 1
    assert round(out["totals"]["cost"], 4) == round(0.0075 + 0.005 + 0.08, 4)
    # image feature is the most expensive → first
    assert out["by_feature"][0]["name"] == "ads/image"
    models = {r["name"] for r in out["by_model"]}
    assert {"gpt-4o", "gpt-image-1"} <= models
    users = {r["name"] for r in out["by_user"]}
    assert {"a@x.com", "b@x.com"} <= users


def test_recent_filters_by_kind():
    from app.routers.admin_ai_usage_router import recent
    db = AsyncMongoMockClient()["t"]
    _seed(db)
    out = _run(recent(limit=100, feature=None, user=None, kind="image", days=30, _admin={}, db=db))
    assert out["count"] == 2
    assert all(r["kind"] == "image" for r in out["items"])
    assert all("id" in r for r in out["items"])
