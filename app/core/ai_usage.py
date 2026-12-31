"""
App-wide OpenAI usage audit log.

Every OpenAI call in this backend goes through the SDK's resource classes
(`chat.completions.create`, `embeddings.create`, `images.generate/edit`,
`audio.transcriptions.create`, and the structured `...parse`). Instead of
editing the ~60 call sites, we wrap those methods ONCE at startup
(`install()`), so every call — whoever constructed the client, sync or async —
is measured in one place.

For each call we record: who (user), what (feature/route), the model, token /
image / audio usage, an ESTIMATED cost, which key slot was used, latency, and
success/error. Rows land in the `ai_usage` collection and as a structured log
line (so CloudWatch has it even if the DB write is dropped).

Design rules, in order of importance:
  1. Never break a real AI call. Every wrapper calls the original first; all
     measurement is wrapped in try/except and can only ever be skipped.
  2. Never block the request. Rows are pushed to an in-memory queue and written
     by one background task; a full queue drops rows rather than waiting. This
     also lets the sync client (which runs inside run_in_executor worker
     threads, with no event loop) record without touching Mongo from the thread.
  3. Cost is an ESTIMATE from a local price table, not a bill — the authoritative
     figure is the OpenAI dashboard. Tokens are exact; image/audio are approx.
"""
from __future__ import annotations

import contextvars
import inspect
import queue
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Optional

COLLECTION = "ai_usage"

# ── Request context (set by middleware, read by the wrappers) ────────────────
# contextvars propagate into asyncio tasks automatically, but NOT into the threads
# that `loop.run_in_executor(None, …)` uses (only asyncio.to_thread copies context).
# Many OpenAI calls run there (sync client via run_in_executor), so without help a
# scheduled job's user/feature would be lost in the worker thread and the call would
# show as "Automated / System". install_context_executor() (called at startup) swaps
# in a default executor that copies the context on submit, so a sync OpenAI call made
# from a worker thread still sees the user/feature the job set.
ctx_user_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("ai_user_id", default=None)
ctx_user_email: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("ai_user_email", default=None)
ctx_workspace: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("ai_workspace", default=None)
ctx_feature: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("ai_feature", default=None)


class _ContextExecutor(ThreadPoolExecutor):
    """A thread pool that copies the caller's contextvars into each worker, so code run via
    ``loop.run_in_executor(None, …)`` — e.g. a sync OpenAI call from a scheduled job — keeps the
    user/workspace/feature the caller set. Standard ``run_in_executor`` does not do this."""

    def submit(self, fn, /, *args, **kwargs):  # type: ignore[override]
        ctx = contextvars.copy_context()
        return super().submit(lambda: ctx.run(fn, *args, **kwargs))


def install_context_executor() -> None:
    """Make the running loop's default executor copy context into its threads. Call once at startup
    (needs a running loop). Best-effort: a failure just leaves the standard executor in place."""
    try:
        import asyncio
        loop = asyncio.get_running_loop()
        loop.set_default_executor(_ContextExecutor())
        print("[ai_usage] context-propagating executor installed", flush=True)
    except Exception as e:
        print(f"[ai_usage] could not install context executor: {e}", flush=True)


def set_context(*, user_id=None, user_email=None, workspace_id=None, feature=None) -> None:
    if user_id is not None:
        ctx_user_id.set(user_id)
    if user_email is not None:
        ctx_user_email.set(user_email)
    if workspace_id is not None:
        ctx_workspace.set(workspace_id)
    if feature is not None:
        ctx_feature.set(feature)


# Which feature a code path belongs to, by a fragment of its file path. Ordered
# most-specific first; the innermost matching frame wins, so an onebox handler
# that calls image_lab is recorded as "image" (matching the key it uses). Keep
# this in step with the openai_key_for() routing in config.py.
_FEATURE_BY_PATH = (
    ("image_lab", "image"),
    ("visual_engine_v2", "image"),
    ("agents/jane_ads", "ads"),
    ("agents/social_media_manager", "content"),
    ("agents/brand_intel", "intel"),
    ("agents/competitors", "intel"),
    ("agents/market_intelligence", "intel"),
    ("agents/inbox", "onebox"),
    ("agents/catalog", "onebox"),
    ("agents/checkout", "onebox"),
)


def _feature_for_path(filename: str) -> Optional[str]:
    fn = (filename or "").replace("\\", "/")
    for frag, feat in _FEATURE_BY_PATH:
        if frag in fn:
            return feat
    return None


def _infer_feature() -> str:
    """Best-effort feature from the call stack, for calls made outside an HTTP
    request (background workers, webhooks, tasks) where the contextvar is unset.
    Walks innermost→outermost and returns the first app module it recognises."""
    try:
        import sys
        frame = sys._getframe(1)
        while frame is not None:
            feat = _feature_for_path(frame.f_code.co_filename or "")
            if feat:
                return feat
            frame = frame.f_back
    except Exception:
        pass
    return "unknown"


# ── Price table — USD per 1,000,000 tokens (input, output) ───────────────────
# Estimate only, for relative attribution. Keep the big current models here;
# unknown models still get logged with cost 0 and are flagged (model recorded),
# so a missing price never loses the row — it just shows as $0 until added.
# Keyed by the model the API actually served (response.model). app/core/ai_models.py
# rewrites retired names to the current GPT-6 tiers before the call, so those are the
# names that show up at runtime; the older names are kept for the odd call that isn't
# rewritten and so historical rows still price.
_CHAT_PRICES = {
    # current tiers (app/core/ai_models.py)
    "gpt-6.2-sol":  (2.0, 10.0),
    "gpt-6-luna":   (0.50, 2.0),
    "gpt-6":        (1.0, 5.0),
    # still-valid / passthrough
    "gpt-5":        (1.25, 10.0),
    "gpt-5-mini":   (0.25, 2.0),
    "gpt-5-nano":   (0.05, 0.40),
    # legacy (rewritten at runtime; kept for pricing stray/historical calls)
    "gpt-4.1":      (2.0, 8.0),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1-nano": (0.10, 0.40),
    "gpt-4o":       (2.5, 10.0),
    "gpt-4o-mini":  (0.15, 0.60),
    "o3":           (2.0, 8.0),
    "o4-mini":      (1.10, 4.40),
}
_EMBED_PRICES = {  # input only
    "text-embedding-3-small": 0.02,
    "text-embedding-3-large": 0.13,
}
# Rough per-image estimate (USD). gpt-image-1 varies by size/quality; this is a
# mid estimate so image spend shows up proportionally, not to the cent.
_IMAGE_PRICE_EACH = {
    "gpt-image-2.6-sunburst": 0.08,  # edit / high quality
    "gpt-image-2.6-flare":    0.04,  # generate
    "gpt-image-2":            0.04,
    "gpt-image-1":            0.04,
    "dall-e-3":               0.04,
    "dall-e-2":               0.02,
}
_IMAGE_PRICE_DEFAULT = 0.04  # so an image call is never recorded at $0 just for a missing key
_AUDIO_PRICE_PER_MIN = {  # whisper + gpt-4o transcribe family
    "whisper-1": 0.006,
    "gpt-4o-transcribe": 0.006,
    "gpt-4o-mini-transcribe": 0.003,
}


def _match(table: dict, model: str):
    """Longest-prefix match so dated variants (gpt-4o-2024-…) still price."""
    best = None
    for key, val in table.items():
        if model == key or model.startswith(key):
            if best is None or len(key) > len(best[0]):
                best = (key, val)
    return best[1] if best else None


def _chat_cost(model: str, inp: int, out: int) -> float:
    p = _match(_CHAT_PRICES, model or "")
    if not p:
        return 0.0
    return round((inp * p[0] + out * p[1]) / 1_000_000, 6)


def _embed_cost(model: str, inp: int) -> float:
    p = _match(_EMBED_PRICES, model or "")
    return round(inp * p / 1_000_000, 6) if p else 0.0


def _image_cost(model: str, n: int) -> float:
    p = _match(_IMAGE_PRICE_EACH, model or "")
    if p is None:
        p = _IMAGE_PRICE_DEFAULT
    return round(p * max(1, n), 6)


def _audio_cost(model: str, seconds: float) -> float:
    p = _match(_AUDIO_PRICE_PER_MIN, model or "")
    return round((p or 0.0) * (seconds / 60.0), 6) if p and seconds else 0.0


# ── The write path: queue + one background drainer ───────────────────────────
_queue: "queue.Queue[dict]" = queue.Queue(maxsize=20000)
_installed = False
_dropped = 0


def _key_label(api_key: str) -> str:
    """Which configured key slot this value matches: a per-feature label once the
    keys are split (onebox/content/ads/intel/image), else 'main' for the shared
    key. While a feature still shares the shared key, its calls read as 'main'."""
    try:
        from app.core.config import settings
        if not api_key:
            return "other"
        # Dedicated per-feature keys take priority over the shared key.
        for feature, field in settings._OPENAI_FEATURE_KEYS.items():
            value = (getattr(settings, field, "") or "").strip()
            if value and api_key == value:
                return feature
        if api_key == settings.OPENAI_API_KEY:
            return "main"
    except Exception:
        pass
    return "other"


def _record(event: dict) -> None:
    """Push one row. Never raises, never blocks."""
    global _dropped
    try:
        event.setdefault("at", datetime.now(timezone.utc))
        try:
            _queue.put_nowait(event)
        except queue.Full:
            _dropped += 1
        # Structured log line — CloudWatch keeps this even if the DB write drops.
        print(
            f"[ai_usage] feature={event.get('feature')} user={event.get('user_email')} "
            f"model={event.get('model')} kind={event.get('kind')} "
            f"in={event.get('input_tokens')} out={event.get('output_tokens')} "
            f"imgs={event.get('image_count')} cost=${event.get('estimated_cost_usd')} "
            f"ms={event.get('latency_ms')} ok={event.get('ok')}",
            flush=True,
        )
    except Exception:
        pass


async def drain_loop() -> None:
    """Started once at startup. Batches rows into Mongo; failures are swallowed."""
    from app.database import get_db
    import asyncio
    while True:
        try:
            await asyncio.sleep(2.0)
            batch = []
            while len(batch) < 500:
                try:
                    batch.append(_queue.get_nowait())
                except queue.Empty:
                    break
            if batch:
                try:
                    await get_db()[COLLECTION].insert_many(batch, ordered=False)
                except Exception as e:
                    print(f"[ai_usage] drain insert failed ({len(batch)} rows): {e}", flush=True)
        except Exception as e:
            print(f"[ai_usage] drain loop error: {e}", flush=True)
            await asyncio.sleep(5.0)


async def ensure_indexes() -> None:
    try:
        from app.database import get_db
        col = get_db()[COLLECTION]
        await col.create_index([("at", -1)])
        await col.create_index([("workspace_id", 1), ("at", -1)])
        await col.create_index([("feature", 1), ("at", -1)])
        await col.create_index([("user_id", 1), ("at", -1)])
    except Exception as e:
        print(f"[ai_usage] ensure_indexes failed: {e}", flush=True)


# ── Usage extraction from a response ─────────────────────────────────────────
def _tokens(resp: Any) -> tuple[int, int]:
    u = getattr(resp, "usage", None)
    if not u:
        return 0, 0
    return (int(getattr(u, "prompt_tokens", 0) or getattr(u, "input_tokens", 0) or 0),
            int(getattr(u, "completion_tokens", 0) or getattr(u, "output_tokens", 0) or 0))


def _event(kind: str, model: str, api_key: str, ms: int, ok: bool,
           inp=0, out=0, images=0, seconds=0.0, cost=0.0, error: str = "") -> dict:
    return {
        "at": datetime.now(timezone.utc),
        "feature": ctx_feature.get() or _infer_feature(),
        "user_id": ctx_user_id.get(),
        "user_email": ctx_user_email.get(),
        "workspace_id": ctx_workspace.get(),
        "kind": kind,
        "model": model or "",
        "key_label": _key_label(api_key),
        "input_tokens": inp,
        "output_tokens": out,
        "image_count": images,
        "audio_seconds": round(seconds, 2) if seconds else 0,
        "estimated_cost_usd": cost,
        "latency_ms": ms,
        "ok": ok,
        "error": (error or "")[:300],
    }


def _api_key_of(resource) -> str:
    try:
        return getattr(getattr(resource, "_client", None), "api_key", "") or ""
    except Exception:
        return ""


def _finish(resource, kind, kwargs, resp, ms, ok, error=""):
    """Build + queue the row for one completed (or failed) call. Best-effort."""
    try:
        requested = (kwargs.get("model") if isinstance(kwargs, dict) else "") or ""
        # Prefer the model the API actually served — ai_models.py rewrites retired
        # names before the call, and response.model reflects the real one.
        model = (getattr(resp, "model", None) or requested) if ok else requested
        api_key = _api_key_of(resource)
        if not ok:
            _record(_event(kind, model, api_key, ms, False, error=error))
            return
        if kind in ("chat", "parse"):
            inp, out = _tokens(resp)
            _record(_event(kind, model, api_key, ms, True, inp=inp, out=out,
                           cost=_chat_cost(model, inp, out)))
        elif kind == "embedding":
            inp, _ = _tokens(resp)
            # embeddings count tokens as prompt/input; input list length as fallback
            _record(_event(kind, model, api_key, ms, True, inp=inp,
                           cost=_embed_cost(model, inp)))
        elif kind == "image":
            n = 0
            try:
                n = len(getattr(resp, "data", []) or [])
            except Exception:
                n = 1
            inp, out = _tokens(resp)  # gpt-image-1 may report token usage too
            cost = _image_cost(model, n) + _chat_cost(model, inp, out)
            _record(_event(kind, model, api_key, ms, True, inp=inp, out=out,
                           images=n, cost=cost))
        elif kind == "audio":
            secs = 0.0
            try:
                secs = float(getattr(resp, "duration", 0) or 0)
            except Exception:
                secs = 0.0
            _record(_event(kind, model, api_key, ms, True, seconds=secs,
                           cost=_audio_cost(model, secs)))
        else:
            _record(_event(kind, model, api_key, ms, True))
    except Exception:
        pass


# ── The wrappers ─────────────────────────────────────────────────────────────
def _wrap_sync(orig, kind):
    def wrapper(self, *args, **kwargs):
        t0 = time.perf_counter()
        try:
            resp = orig(self, *args, **kwargs)
        except Exception as e:
            _finish(self, kind, kwargs, None, int((time.perf_counter() - t0) * 1000), False, str(e))
            raise
        _finish(self, kind, kwargs, resp, int((time.perf_counter() - t0) * 1000), True)
        return resp
    wrapper.__ai_wrapped__ = True
    return wrapper


def _wrap_async(orig, kind):
    async def wrapper(self, *args, **kwargs):
        t0 = time.perf_counter()
        try:
            resp = orig(self, *args, **kwargs)
            if inspect.isawaitable(resp):
                resp = await resp
        except Exception as e:
            _finish(self, kind, kwargs, None, int((time.perf_counter() - t0) * 1000), False, str(e))
            raise
        _finish(self, kind, kwargs, resp, int((time.perf_counter() - t0) * 1000), True)
        return resp
    wrapper.__ai_wrapped__ = True
    return wrapper


def _patch(mod_path: str, cls_name: str, meth: str, kind: str, is_async: bool) -> None:
    try:
        import importlib
        cls = getattr(importlib.import_module(mod_path), cls_name)
        orig = getattr(cls, meth, None)
        if orig is None or getattr(orig, "__ai_wrapped__", False):
            return
        setattr(cls, meth, (_wrap_async if is_async else _wrap_sync)(orig, kind))
    except Exception as e:
        print(f"[ai_usage] could not patch {cls_name}.{meth}: {e}", flush=True)


def install() -> None:
    """Patch every OpenAI call method once. Safe to call more than once."""
    global _installed
    if _installed:
        return
    _installed = True
    C = "openai.resources.chat.completions"
    E = "openai.resources.embeddings"
    I = "openai.resources.images"
    A = "openai.resources.audio.transcriptions"
    _patch(C, "Completions", "create", "chat", False)
    _patch(C, "AsyncCompletions", "create", "chat", True)
    # Covers both client.chat.completions.parse and client.beta.chat.completions.parse:
    # in this SDK the beta accessor reuses the same Completions class, so one patch does both.
    _patch(C, "Completions", "parse", "parse", False)
    _patch(C, "AsyncCompletions", "parse", "parse", True)
    _patch(E, "Embeddings", "create", "embedding", False)
    _patch(E, "AsyncEmbeddings", "create", "embedding", True)
    _patch(I, "Images", "generate", "image", False)
    _patch(I, "Images", "edit", "image", False)
    _patch(I, "AsyncImages", "generate", "image", True)
    _patch(I, "AsyncImages", "edit", "image", True)
    _patch(A, "Transcriptions", "create", "audio", False)
    _patch(A, "AsyncTranscriptions", "create", "audio", True)
    print("[ai_usage] OpenAI usage tracking installed", flush=True)
