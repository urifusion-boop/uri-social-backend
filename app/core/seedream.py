"""Seedream 5.5 (ByteDance) through OpenRouter: Uri's second image model.

Same job as OpenAI's images.edit / images.generate: instructions, optional reference images (product
photos, logos), a size. Seedream has no edit endpoint and no quality setting: reference images go in
input_references (up to 10) and the size becomes an aspect ratio at 1.5K. Watermark off, PNG back.

Price (OpenRouter, Dec 2026): $0.02 a picture at 1.5K plus $0.008 per reference image, and OpenRouter
adds 5.5% when credit is bought. Measured on 12 real jobs 2026-12-14: exactly that, 15-37 s each.

Used for customers through app/core/image_engine.py when Seedream is switched on as the main image model,
with GPT as the automatic backup. The admin Image test page also uses it directly.
"""
from __future__ import annotations

import asyncio
import base64
import os
import time
from math import gcd
from typing import Optional

import httpx

URL = "https://openrouter.ai/api/v1/images"
MODEL = "bytedance-seed/seedream-5-5"
RESOLUTION = "1.5K"
MAX_REFERENCES = 10
PRICE, PER_REFERENCE, FEE = 0.02, 0.008, 0.055
# The aspect ratios Seedream takes; a size maps to the nearest.
ASPECTS = ("1:1", "4:5", "5:4", "3:4", "4:3", "2:3", "3:2", "9:16", "16:9", "21:9")


class SeedreamError(Exception):
    def __init__(self, message: str = "", status: int = 0):
        super().__init__(message)
        self.status = status


def aspect_of(size: Optional[str]) -> str:
    """"1024x1536" -> "2:3"; anything unreadable or "auto" -> "1:1"."""
    try:
        w, h = (int(x) for x in str(size).lower().split("x"))
    except (TypeError, ValueError):
        return "1:1"
    if w <= 0 or h <= 0:
        return "1:1"
    g = gcd(w, h)
    exact = f"{w // g}:{h // g}"
    if exact in ASPECTS:
        return exact
    return min(ASPECTS, key=lambda a: abs(int(a.split(":")[0]) / int(a.split(":")[1]) - w / h))


def _mime(data: bytes) -> str:
    return "image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/webp" if data[8:12] == b"WEBP" else "image/jpeg"


def expected_cost(references: int) -> float:
    """What a picture costs including OpenRouter's fee, in dollars."""
    return round((PRICE + PER_REFERENCE * min(references, MAX_REFERENCES)) * (1 + FEE), 4)


def request_body(prompt: str, images: list[bytes], size: Optional[str]) -> dict:
    body = {"model": MODEL, "prompt": prompt, "aspect_ratio": aspect_of(size), "resolution": RESOLUTION, "n": 1,
            "output_format": "png", "response_format": "b64_json", "watermark": False,
            # Never let OpenRouter send our customers' photos to a provider that keeps them for training.
            "provider": {"data_collection": "deny", "allow_fallbacks": False}}
    if images:
        body["input_references"] = [
            {"type": "image_url", "image_url": {"url": f"data:{_mime(b)};base64,{base64.b64encode(b).decode()}"}}
            for b in images[:MAX_REFERENCES]]
    return body


_KEY_CACHE: dict = {"value": "", "at": 0.0}
_KEY_TTL = 600  # seconds; a rotated key is picked up within ten minutes


def key_param() -> str:
    """Which SSM parameter holds the key: OPENROUTER_API_KEY_PARAM, else this environment's default.
    Prod reads /uri/social-backend/prod/OPENROUTER_API_KEY itself (the task role can read SSM), so storing
    that parameter is all it takes to turn Seedream on there; until it exists prod stays on GPT."""
    from app.core.config import settings
    explicit = (getattr(settings, "OPENROUTER_API_KEY_PARAM", "") or "").strip()
    if explicit:
        return explicit
    env = os.environ.get("APP_ENV", "").lower()
    if env in ("development", "dev"):
        return "/uri/social-backend/dev/OPENROUTER_API_KEY"
    if env in ("production", "prod"):
        return "/uri/social-backend/prod/OPENROUTER_API_KEY"
    return ""


def _read_param(name: str) -> str:
    import boto3
    region = os.environ.get("AWS_REGION") or "eu-west-1"
    resp = boto3.client("ssm", region_name=region).get_parameter(Name=name, WithDecryption=True)
    return (resp.get("Parameter") or {}).get("Value") or ""


def key_now() -> str:
    """The OpenRouter key: OPENROUTER_API_KEY if set, else the SSM parameter (cached). "" when neither.
    Blocking (an SSM read at most every ten minutes): call it from a thread, or use resolve_key()."""
    from app.core.config import settings
    direct = (getattr(settings, "OPENROUTER_API_KEY", "") or "").strip()
    if direct:
        return direct
    if time.monotonic() - _KEY_CACHE["at"] < _KEY_TTL and _KEY_CACHE["at"]:
        return _KEY_CACHE["value"]
    name = key_param()
    if not name:
        return ""
    try:
        value = _read_param(name).strip()
    except Exception as e:  # missing parameter, no permission, AWS down: Seedream is simply unavailable
        if "ParameterNotFound" not in type(e).__name__ + str(e):  # not stored yet is normal: stay quiet
            print(f"[seedream] key not readable from {name}: {type(e).__name__}", flush=True)
        value = ""
    _KEY_CACHE.update(value=value, at=time.monotonic())
    return value


async def resolve_key() -> str:
    """key_now() without blocking the event loop."""
    from app.core.config import settings
    if (getattr(settings, "OPENROUTER_API_KEY", "") or "").strip() or \
            (_KEY_CACHE["at"] and time.monotonic() - _KEY_CACHE["at"] < _KEY_TTL):
        return key_now()
    return await asyncio.get_running_loop().run_in_executor(None, key_now)


def _answer(r: httpx.Response, start: float) -> dict:
    if r.status_code != 200:
        raise SeedreamError(f"OpenRouter said {r.status_code}: {r.text[:300]}", status=r.status_code)
    data = r.json()
    try:
        image = base64.b64decode(data["data"][0]["b64_json"])
    except (KeyError, IndexError, TypeError, ValueError) as e:
        raise SeedreamError("OpenRouter's answer had no image.") from e
    return {"image": image, "cost": (data.get("usage") or {}).get("cost"), "seconds": round(time.monotonic() - start, 1)}


def generate_sync(prompt: str, images: Optional[list[bytes]] = None, size: Optional[str] = "1024x1536", *,
                  api_key: str = "", timeout: float = 300, client: Optional[httpx.Client] = None) -> dict:
    """generate() for code that calls OpenAI's images API synchronously (it runs in worker threads)."""
    api_key = api_key or key_now()
    if not api_key:
        raise SeedreamError("No OpenRouter key is set (OPENROUTER_API_KEY or its SSM parameter).")
    body = request_body(prompt, list(images or []), size)
    start = time.monotonic()
    own = client is None
    client = client or httpx.Client(timeout=timeout)
    try:
        r = client.post(URL, json=body, headers={"Authorization": f"Bearer {api_key}"})
    except httpx.HTTPError as e:
        raise SeedreamError(f"OpenRouter didn't answer: {type(e).__name__}") from e
    finally:
        if own:
            client.close()
    return _answer(r, start)


async def generate(prompt: str, images: Optional[list[bytes]] = None, size: Optional[str] = "1024x1536", *,
                   api_key: str = "", timeout: float = 300, client: Optional[httpx.AsyncClient] = None) -> dict:
    """{"image": PNG bytes, "cost": dollars OpenRouter charged (before its fee), "seconds"}. Raises SeedreamError."""
    if not api_key:
        api_key = await resolve_key()
    if not api_key:
        raise SeedreamError("No OpenRouter key is set (OPENROUTER_API_KEY or its SSM parameter).")
    body = request_body(prompt, list(images or []), size)
    start = time.monotonic()
    own = client is None
    client = client or httpx.AsyncClient(timeout=timeout)
    try:
        r = await client.post(URL, json=body, headers={"Authorization": f"Bearer {api_key}"})
    except httpx.HTTPError as e:
        raise SeedreamError(f"OpenRouter didn't answer: {type(e).__name__}") from e
    finally:
        if own:
            await client.aclose()
    return _answer(r, start)
