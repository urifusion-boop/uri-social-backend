"""Twin mode for the admin Image test page: while it is on, every picture Uri asks GPT for anywhere in
the app (Create, regenerate, edit, ads...) is also sent to Seedream with exactly the same request: the
same instructions, which Uri builds from the Brand Playbook (visual styles, colours, fonts, logo), the
same uploaded product photos and the same shape. Both raw pictures are saved as one Image test run, so
the team can judge them blind on the page, the same way as a hand-written test.

Off unless a switch file exists in this environment's media bucket:

    s3://$S3_MEDIA_BUCKET/image-lab/twin-switch.json   {"on": true, "until": "<ISO time>", "max": 20}

It turns itself off at "until", and each server process twins at most "max" pictures. The page flips
the switch (app/image_lab/router.py). Work happens in a background thread after GPT has answered, so
it never slows or changes the picture the app is making; any failure is only logged.
Runs are written to image-lab/twin-runs/<id>.json and the page copies them into its list when opened.
Masked edits (Uri erasing an old logo before re-drawing it) are skipped: Seedream has no masks.

Finished look: for the main picture step (ImageContentService._generate_platform_image, used by Create,
regenerate, edit and ads) the comparison is of FINISHED pictures. GPT's side is the final picture the
app produced, logo included. Seedream's picture is cut to the same size and gets the brand logo from
the same code (_overlay_logo) with the same position and size. Other picture steps (custom visual
guides, pasted product photos) are compared as they come from the models, marked "before logo".
"""
from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Optional

from app.core import image_capture

SWITCH_KEY = "image-lab/twin-switch.json"
RUNS = "image-lab/twin-runs/"
CHECK_EVERY = 30            # seconds between reads of the switch file

_state: dict[str, Any] = {"at": -1e9, "on": False, "max": 0, "until": None}
_twinned = 0
_lock = threading.Lock()
# Set while the Image test page itself calls GPT, so its own tests are not twinned a second time.
skip: ContextVar[bool] = ContextVar("image_twin_skip", default=False)
# Set while one finished picture is being made, so its GPT calls are collected instead of twinned raw.
collector: ContextVar[Optional[list]] = ContextVar("image_twin_collector", default=None)
_tasks: set = set()


def _s3():
    from app.utils import s3_upload
    return s3_upload._s3_client, s3_upload._S3_BUCKET


def read_switch() -> dict:
    """{"on", "until", "max"} as stored now; off when there is no switch file or it has expired."""
    try:
        s3, bucket = _s3()
        doc = json.loads(s3.get_object(Bucket=bucket, Key=SWITCH_KEY)["Body"].read()) if bucket else {}
        until = datetime.fromisoformat(str(doc.get("until")).replace("Z", "+00:00"))
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        on = bool(doc.get("on")) and until > datetime.now(timezone.utc)
        return {"on": on, "until": until.isoformat() if on else None, "max": int(doc.get("max") or 0)}
    except Exception:
        return {"on": False, "until": None, "max": 0}


def write_switch(on: bool, until: Optional[datetime], most: int, by: str) -> None:
    s3, bucket = _s3()
    body = {"on": on, "until": until.isoformat() if until else datetime.now(timezone.utc).isoformat(),
            "max": most, "by": by, "set_at": datetime.now(timezone.utc).isoformat()}
    s3.put_object(Bucket=bucket, Key=SWITCH_KEY, Body=json.dumps(body).encode(), ContentType="application/json")
    _state["at"] = -1e9         # this process sees the change at once


def _switch_on() -> bool:
    now = time.monotonic()
    if now - _state["at"] >= CHECK_EVERY:
        sw = read_switch()
        _state.update(at=now, on=sw["on"], max=sw["max"], until=sw["until"])
    return bool(_state["on"])


def snapshot(kwargs: dict, endpoint: str) -> Optional[dict]:
    """What is about to be sent to GPT, when twin mode is on and the request suits Seedream. Never raises."""
    try:
        if skip.get() or not _switch_on() or kwargs.get("mask") is not None:
            return None
        from app.core import image_engine
        if image_engine.seedream_is_main():
            return None             # GPT is now the backup: comparing Seedream with itself says nothing
        with _lock:
            if _state["max"] and _twinned >= _state["max"]:
                return None
        prompt = kwargs.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return None
        images = kwargs.get("image")
        images = images if isinstance(images, list) else ([images] if images is not None else [])
        return {"endpoint": endpoint, "prompt": prompt, "size": kwargs.get("size"),
                "model": kwargs.get("model"), "quality": kwargs.get("quality"),
                "images": [b for b in (image_capture._bytes_of(i) for i in images) if b]}
    except Exception:
        return None


def save(snap: Optional[dict], response: Any, seconds: float) -> None:
    """Send the same request to Seedream and store both pictures, in the background."""
    if not snap:
        return
    calls = collector.get()
    if calls is not None:       # part of a finished picture: compared once that picture is done
        calls.append((snap, response, seconds))
        return
    global _twinned
    with _lock:
        if _state["max"] and _twinned >= _state["max"]:
            return
        _twinned += 1
    threading.Thread(target=lambda: asyncio.run(_twin(snap, response, seconds)), daemon=True).start()


def _usage(response: Any) -> Optional[dict]:
    usage = getattr(response, "usage", None)
    try:
        return usage.model_dump() if hasattr(usage, "model_dump") else (usage if isinstance(usage, dict) else None)
    except Exception:
        return None


async def _twin(snap: dict, response: Any, gpt_seconds: float) -> None:
    from app.core import seedream
    from app.image_lab import service
    from app.utils.s3_upload import upload_bytes
    try:
        data = getattr(response, "data", None) or []
        b64 = getattr(data[0], "b64_json", None) if data else None
        if not b64:
            return
        run_id = "app-" + uuid.uuid4().hex[:12]
        folder = f"image-lab/{run_id}"
        size = ask_size(snap.get("size"))
        results: dict[str, Any] = {"gpt": {
            "url": await upload_bytes(base64.b64decode(b64), folder=folder),
            "cost": service.gpt_cost(_usage(response)), "seconds": round(gpt_seconds, 1),
            "model": snap.get("model") or "", "quality": snap.get("quality") or "", "logo": False}}
        try:
            out = await seedream.generate(snap["prompt"], snap["images"][:seedream.MAX_REFERENCES], size)
            cost = out.get("cost")
            results["seedream"] = {"url": await upload_bytes(out["image"], folder=folder),
                                   "cost": round(cost * (1 + seedream.FEE), 4) if cost is not None else None,
                                   "seconds": out["seconds"], "model": seedream.MODEL, "logo": False}
        except Exception as e:
            results["seedream"] = {"error": (str(e) or type(e).__name__)[:300]}
        doc = {"id": run_id, "at": datetime.now(timezone.utc).isoformat(), "by": "app", "source": "app",
               "stage": "raw", "endpoint": snap["endpoint"], "prompt": snap["prompt"][:20000], "size": size,
               "engines": ["gpt", "seedream"],
               "references": [await upload_bytes(i, folder=folder) for i in snap["images"]],
               "results": results, "verdict": None}
        s3, bucket = _s3()
        s3.put_object(Bucket=bucket, Key=f"{RUNS}{run_id}.json", Body=json.dumps(doc).encode(),
                      ContentType="application/json")
    except Exception as e:      # a test aid must never disturb the app
        print(f"[image-twin] not saved: {type(e).__name__}: {str(e)[:200]}", flush=True)


def _write_run(doc: dict) -> None:
    s3, bucket = _s3()
    s3.put_object(Bucket=bucket, Key=f"{RUNS}{doc['id']}.json", Body=json.dumps(doc).encode(),
                  ContentType="application/json")


def wrap_platform_images() -> None:
    """Follow ImageContentService._generate_platform_image so twin runs compare finished pictures."""
    from app.agents.social_media_manager.services.image_content_service import ImageContentService as ICS
    orig = ICS.__dict__["_generate_platform_image"].__func__
    if getattr(orig, "_twin_wrapped", False):
        return

    async def wrapped(*args: Any, **kwargs: Any):
        if skip.get() or collector.get() is not None or not _switch_on():
            return await orig(*args, **kwargs)
        with _lock:
            if _state["max"] and _twinned >= _state["max"]:
                return await orig(*args, **kwargs)
        calls: list = []
        token = collector.set(calls)
        try:
            result = await orig(*args, **kwargs)
        finally:
            collector.reset(token)
        if calls:
            brand = kwargs.get("brand_context") if "brand_context" in kwargs else (args[3] if len(args) > 3 else None)
            platform = kwargs.get("platform") if "platform" in kwargs else (args[0] if args else None)
            _start_finished(calls[0], result, {**dict(brand or {}), "_twin_platform": platform})
        return result

    wrapped._twin_wrapped = True
    ICS._generate_platform_image = staticmethod(wrapped)


def _start_finished(call: tuple, result: Any, brand: dict) -> None:
    global _twinned
    with _lock:
        if _state["max"] and _twinned >= _state["max"]:
            return
        _twinned += 1
    task = asyncio.get_running_loop().create_task(_finished(call, result, brand))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _image_bytes(url: str) -> Optional[bytes]:
    if not url:
        return None
    if url.startswith("data:"):
        return base64.b64decode(url.split(",", 1)[1])
    import httpx
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(url)
        r.raise_for_status()
        return r.content


def _dims(data: bytes) -> tuple[int, int]:
    import io
    from PIL import Image
    with Image.open(io.BytesIO(data)) as im:
        return im.size


def ask_size(size: Any) -> str:
    """The exact shape GPT was asked for (Uri asks for the post's own shape, e.g. 1088x1360 for 4:5), so
    Seedream is asked for the same shape; seedream.aspect_of picks its nearest supported ratio."""
    try:
        w, h = (int(x) for x in str(size).lower().split("x"))
        if w > 0 and h > 0:
            return f"{w}x{h}"
    except (TypeError, ValueError):
        pass
    return "1024x1536"


def finish_like_gpt(seedream_png: bytes, logo_url: str, position: str, logo_size: str,
                    platform: Any = None) -> tuple[bytes, bool]:
    """Seedream's whole picture, at its own size (nothing cut off), with the brand logo put on by the
    app's own code at the same position and size setting as the GPT picture (and the same platform,
    so a TikTok logo stays clear of the app's search bar on both)."""
    import io
    from PIL import Image
    from app.agents.social_media_manager.services.image_content_service import ImageContentService as ICS
    buf = io.BytesIO()
    Image.open(io.BytesIO(seedream_png)).convert("RGB").save(buf, format="WEBP", quality=97)
    b64 = base64.b64encode(buf.getvalue()).decode()
    logo = False
    if logo_url:
        out, geometry = ICS._overlay_logo(b64, logo_url, position, logo_size, return_geometry=True, platform=platform)
        logo = bool(geometry)
        b64 = out or b64
    return base64.b64decode(b64), logo


async def _finished(call: tuple, result: Any, brand: dict) -> None:
    from app.core import seedream
    from app.image_lab import service
    from app.utils.s3_upload import upload_bytes
    snap, response, gpt_seconds = call
    try:
        data = (result or {}).get("responseData") or {} if (result or {}).get("status") else {}
        final = await _image_bytes(data.get("image_url") or "")
        if not final:
            return
        placement = data.get("logo_placement") or {}
        logo_url = str(brand.get("logo_url") or "")
        position = placement.get("position") or brand.get("logo_position") or "bottom_right"
        logo_size = placement.get("logo_size") or brand.get("logo_size") or "small"
        width, height = _dims(final)
        run_id = "app-" + uuid.uuid4().hex[:12]
        folder = f"image-lab/{run_id}"
        size = ask_size(snap.get("size"))
        results: dict[str, Any] = {"gpt": {
            "url": await upload_bytes(final, folder=folder),
            "cost": service.gpt_cost(_usage(response)), "seconds": round(gpt_seconds, 1),
            "model": snap.get("model") or "", "quality": snap.get("quality") or "",
            "logo": bool(data.get("logo_placement")), "dimensions": f"{width}x{height}"}}
        try:
            out = await seedream.generate(snap["prompt"], snap["images"][:seedream.MAX_REFERENCES], size)
            loop = asyncio.get_running_loop()
            picture, logo = await loop.run_in_executor(
                None, finish_like_gpt, out["image"], logo_url, position, logo_size, brand.get("_twin_platform"))
            cost = out.get("cost")
            sw, sh = _dims(picture)
            results["seedream"] = {"url": await upload_bytes(picture, folder=folder),
                                   "cost": round(cost * (1 + seedream.FEE), 4) if cost is not None else None,
                                   "seconds": out["seconds"], "model": seedream.MODEL, "logo": logo,
                                   "dimensions": f"{sw}x{sh}"}
        except Exception as e:
            results["seedream"] = {"error": (str(e) or type(e).__name__)[:300]}
        doc = {"id": run_id, "at": datetime.now(timezone.utc).isoformat(), "by": "app", "source": "app",
               "stage": "finished", "endpoint": snap["endpoint"], "prompt": snap["prompt"][:20000],
               "size": f"{width}x{height}" if f"{width}x{height}" in service.SIZES else size,
               "engines": ["gpt", "seedream"],
               "references": [await upload_bytes(i, folder=folder) for i in snap["images"]],
               "results": results, "verdict": None,
               "logo": {"url": logo_url, "position": position, "size": logo_size} if logo_url else None}
        await asyncio.get_running_loop().run_in_executor(None, _write_run, doc)
    except Exception as e:      # a test aid must never disturb the app
        print(f"[image-twin] finished run not saved: {type(e).__name__}: {str(e)[:200]}", flush=True)


def pending_runs(known: set[str]) -> list[dict]:
    """Twin runs in S3 that the page has not copied into its list yet."""
    s3, bucket = _s3()
    if not bucket:
        return []
    out = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=RUNS):
        for obj in page.get("Contents") or []:
            run_id = obj["Key"][len(RUNS):].removesuffix(".json")
            if run_id and run_id not in known:
                try:
                    out.append(json.loads(s3.get_object(Bucket=bucket, Key=obj["Key"])["Body"].read()))
                except Exception:
                    continue
    return out
