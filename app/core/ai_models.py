"""Which OpenAI model each kind of job uses, in one place.

OpenAI retires models on a schedule (gpt-5 on 11 Dec 2026; gpt-4o, gpt-4o-mini and gpt-4.1 on
14 Jan 2027). Each retirement used to mean hunting model names through the code. Code now names a
tier from this module instead, and each tier is a setting, so moving a tier to another model is an
env/SSM change with no deploy:

    SMALL   labels, classification, extraction, short text       (was gpt-4o-mini)
    WRITER  captions, blogs, calendar, ad plans, reading images  (was gpt-4o / gpt-4.1)
    DEEP    long multi-step judgement                            (was gpt-5)

Images work the same way, split by endpoint:

    IMAGE_EDIT      images.edit: product photos, logos, reference images  (was gpt-image-2)
    IMAGE_GENERATE  images.generate: a fresh image from a prompt          (was gpt-image-2)

The GPT-6 models reject settings the gpt-4o family took (a custom temperature, max_tokens, stop,
penalties). install() wraps the OpenAI client once at start-up so every call, including ones that
get their model name from the database or an old default, is sent in a form the model accepts,
and any retired model name is swapped for its tier's current model.
"""
from __future__ import annotations

import functools
import inspect
import time
from typing import Any

from app.core import image_capture, image_engine, image_twin
from app.core.config import settings

SMALL: str = settings.AI_MODEL_SMALL
WRITER: str = settings.AI_MODEL_WRITER
DEEP: str = settings.AI_MODEL_DEEP
IMAGE_EDIT: str = settings.AI_IMAGE_MODEL_EDIT
IMAGE_GENERATE: str = settings.AI_IMAGE_MODEL_GENERATE

# Reasoning effort for the GPT-6 calls that replaced gpt-5.5 / gpt-5.4 on writing where quality shows
# (Jane on WhatsApp, image briefs, reading a website or a product photo, competitor search, ad analysis). In the staging
# side-by-side test on 2026-12-05, gpt-6.2-sol on "low" lost to gpt-5.5 on WhatsApp replies and image
# briefs; on "medium" it won, and still cost 70-80% less.
RICH_EFFORT: str = "medium"

# Retired (or retiring) name -> the model that takes its place.
RETIRED: dict[str, str] = {
    "gpt-4o-mini": SMALL, "gpt-4o-mini-2024-07-18": SMALL,
    "gpt-4.1-mini": SMALL, "gpt-4.1-mini-2025-04-14": SMALL, "gpt-4.1-nano": SMALL,
    "gpt-5-nano": SMALL, "gpt-5-nano-2025-08-07": SMALL,
    "gpt-4o": WRITER, "gpt-4o-2024-08-06": WRITER, "gpt-4o-2024-11-20": WRITER, "chatgpt-4o-latest": WRITER,
    "gpt-4.1": WRITER, "gpt-4.1-2025-04-14": WRITER,
    "gpt-5-mini": WRITER, "gpt-5-mini-2025-08-07": WRITER,
    "gpt-5": DEEP, "gpt-5-2025-08-07": DEEP, "o3": DEEP, "o3-2025-04-16": DEEP,
}

# Retired (or retiring) image models. They take the same arguments and return b64 images like the
# GPT-Image-2.6 models, so each call is sent to the edit or generate model by the endpoint it hits.
# The DALL-E models are not here: their callers read a URL the new models don't return.
RETIRED_IMAGE: frozenset[str] = frozenset({
    "gpt-image-2", "gpt-image-2-2026-04-21",                       # shuts 10 Feb 2027
    "gpt-image-1", "gpt-image-1-mini", "gpt-image-1.5", "gpt-image-1.5-2025-12-16",
    "chatgpt-image-latest",                                         # already shut down
})

# Settings the GPT-6 family refuses (temperature is only accepted at its default of 1).
_UNSUPPORTED = ("presence_penalty", "frequency_penalty", "stop", "top_p")
_REASONING_PREFIXES = ("gpt-5", "gpt-6", "o1", "o3", "o4")


def current(model: str) -> str:
    """The model to actually call for a name found in code, a database record or a default."""
    return RETIRED.get(model, model) if isinstance(model, str) else model


def is_reasoning(model: str) -> bool:
    return isinstance(model, str) and model.startswith(_REASONING_PREFIXES)


def default_effort(model: str) -> str:
    # Luna answers like the old non-reasoning models with effort "none" (fast, no hidden thinking
    # tokens). The bigger GPT-6 models don't accept "none"; "low" is their lightest setting.
    return "none" if "luna" in model else "low"


def adapt_chat(kwargs: dict) -> dict:
    """Chat Completions arguments, rewritten for the model they will reach. Idempotent."""
    model = current(kwargs.get("model"))
    if model is None:
        return kwargs
    kwargs["model"] = model
    if not model.startswith("gpt-6"):
        return kwargs
    effort = kwargs.get("reasoning_effort")
    if not effort:
        effort = kwargs["reasoning_effort"] = default_effort(model)
    if "max_tokens" in kwargs:
        cap = kwargs.pop("max_tokens")
        if cap and "max_completion_tokens" not in kwargs:
            # The cap also covers hidden reasoning; leave room for it so answers aren't cut short.
            kwargs["max_completion_tokens"] = int(cap) + (256 if effort == "none" else 1600)
    temp = kwargs.get("temperature")
    if temp is not None and temp != 1:
        kwargs.pop("temperature")
    for key in _UNSUPPORTED:
        kwargs.pop(key, None)
    return kwargs


def adapt_responses(kwargs: dict) -> dict:
    model = current(kwargs.get("model"))
    if model is None:
        return kwargs
    kwargs["model"] = model
    if model.startswith("gpt-6"):
        temp = kwargs.get("temperature")
        if temp is not None and temp != 1:
            kwargs.pop("temperature")
        kwargs.pop("top_p", None)
    return kwargs


def current_image(model: str, edit: bool) -> str:
    if isinstance(model, str) and model in RETIRED_IMAGE:
        return IMAGE_EDIT if edit else IMAGE_GENERATE
    return model


def _route_to_image_key(kwargs: dict) -> dict:
    """Send every image call to the dedicated image key/project, whatever client made it.

    Image generation is scattered across content, ads, onebox and the standalone image tools,
    and most of those build one OpenAI client (with the content/ads/onebox key) and use it for
    both text and images. Rather than re-key ~15 call sites, we override the Authorization header
    on the image request itself so all image spend bills to one project (uri-image-*). The call's
    *feature* is still inferred from the code path by ai_usage, so in-app attribution is unchanged;
    only which key signs the HTTP request moves. No-op when the image key is the shared key or when
    a caller already set its own Authorization.
    """
    try:
        key = settings.openai_key_for("image")
    except Exception:
        key = ""
    if key:
        hdrs = dict(kwargs.get("extra_headers") or {})
        hdrs.setdefault("Authorization", f"Bearer {key}")
        kwargs["extra_headers"] = hdrs
    return kwargs


def _adapt_image(kwargs: dict, edit: bool) -> dict:
    if "model" not in kwargs:
        return kwargs
    kwargs["model"] = current_image(kwargs["model"], edit)
    if kwargs["model"] in (IMAGE_EDIT, IMAGE_GENERATE) and not kwargs.get("quality"):
        # Left unset, these models pick a costly quality: measured 2026-12-04 at 1024x1536, a
        # generate with no quality cost $0.04-0.07 against $0.01 on gpt-image-2. "medium" is what
        # our own calls ask for, and costs less than gpt-image-2 did at medium ($0.034 vs $0.041).
        kwargs["quality"] = "medium"
    return _route_to_image_key(kwargs)


def adapt_image_edit(kwargs: dict) -> dict:
    return _adapt_image(kwargs, edit=True)


def adapt_image_generate(kwargs: dict) -> dict:
    return _adapt_image(kwargs, edit=False)


def runtime_targets(model: str) -> list[str]:
    """The models a name in code really reaches once install() has run (for the monthly check)."""
    if isinstance(model, str) and model in RETIRED_IMAGE:
        return sorted({IMAGE_EDIT, IMAGE_GENERATE})
    return [current(model)]


def _wrap(fn, adapt, capture: str = ""):
    """capture: "edit" or "generate" for the image endpoints, which app/core/image_capture.py may record
    (only while its switch is on: a staging test aid for comparing image models on the same request)."""
    if getattr(fn, "_uri_adapted", False):
        return fn
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def wrapper(self, *args: Any, **kwargs: Any):
            kwargs = adapt(kwargs)
            if capture:             # Seedream first when it is the main image model; GPT below is the backup
                made, _ = await image_engine.try_seedream_async(kwargs, capture)
                if made is not None:
                    return made
                kwargs = await image_engine.follow_first_slide_async(kwargs, capture)
            snap = image_capture.snapshot(kwargs, capture) if capture else None
            twin = image_twin.snapshot(kwargs, capture) if capture else None
            start = time.monotonic()
            try:
                out = await fn(self, *args, **kwargs)
            except BaseException:
                if capture:
                    image_engine.gpt_failed()
                raise
            if capture:
                image_engine.gpt_made(kwargs, out)
            image_capture.save(snap, out, time.monotonic() - start)
            image_twin.save(twin, out, time.monotonic() - start)
            return out
    else:
        @functools.wraps(fn)
        def wrapper(self, *args: Any, **kwargs: Any):
            kwargs = adapt(kwargs)
            if capture:             # Seedream first when it is the main image model; GPT below is the backup
                made, _ = image_engine.try_seedream(kwargs, capture)
                if made is not None:
                    return made
                kwargs = image_engine.follow_first_slide(kwargs, capture)
            snap = image_capture.snapshot(kwargs, capture) if capture else None
            twin = image_twin.snapshot(kwargs, capture) if capture else None
            start = time.monotonic()
            try:
                out = fn(self, *args, **kwargs)
            except BaseException:
                if capture:
                    image_engine.gpt_failed()
                raise
            if capture:
                image_engine.gpt_made(kwargs, out)
            image_capture.save(snap, out, time.monotonic() - start)
            image_twin.save(twin, out, time.monotonic() - start)
            return out
    wrapper._uri_adapted = True
    return wrapper


_installed = False


def install() -> None:
    """Wrap the OpenAI SDK once per process. Safe to call more than once."""
    global _installed
    if _installed:
        return
    from openai.resources.chat.completions.completions import AsyncCompletions, Completions
    from openai.resources.images import AsyncImages, Images
    from openai.resources.responses.responses import AsyncResponses, Responses

    for cls in (Completions, AsyncCompletions):
        for name in ("create", "parse"):
            if hasattr(cls, name):
                setattr(cls, name, _wrap(getattr(cls, name), adapt_chat))
    for cls in (Responses, AsyncResponses):
        if hasattr(cls, "create"):
            cls.create = _wrap(cls.create, adapt_responses)
    for cls in (Images, AsyncImages):
        cls.edit = _wrap(cls.edit, adapt_image_edit, "edit")
        cls.generate = _wrap(cls.generate, adapt_image_generate, "generate")
    _installed = True
