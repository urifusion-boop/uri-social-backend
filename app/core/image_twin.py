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
        size = snap["size"] if snap["size"] in service.SIZES else "1024x1536"
        results: dict[str, Any] = {"gpt": {
            "url": await upload_bytes(base64.b64decode(b64), folder=folder),
            "cost": service.gpt_cost(_usage(response)), "seconds": round(gpt_seconds, 1),
            "model": snap.get("model") or "", "quality": snap.get("quality") or ""}}
        try:
            out = await seedream.generate(snap["prompt"], snap["images"][:seedream.MAX_REFERENCES], size)
            cost = out.get("cost")
            results["seedream"] = {"url": await upload_bytes(out["image"], folder=folder),
                                   "cost": round(cost * (1 + seedream.FEE), 4) if cost is not None else None,
                                   "seconds": out["seconds"], "model": seedream.MODEL}
        except Exception as e:
            results["seedream"] = {"error": (str(e) or type(e).__name__)[:300]}
        doc = {"id": run_id, "at": datetime.now(timezone.utc).isoformat(), "by": "app", "source": "app",
               "endpoint": snap["endpoint"], "prompt": snap["prompt"][:20000], "size": size,
               "engines": ["gpt", "seedream"],
               "references": [await upload_bytes(i, folder=folder) for i in snap["images"]],
               "results": results, "verdict": None}
        s3, bucket = _s3()
        s3.put_object(Bucket=bucket, Key=f"{RUNS}{run_id}.json", Body=json.dumps(doc).encode(),
                      ContentType="application/json")
    except Exception as e:      # a test aid must never disturb the app
        print(f"[image-twin] not saved: {type(e).__name__}: {str(e)[:200]}", flush=True)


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
