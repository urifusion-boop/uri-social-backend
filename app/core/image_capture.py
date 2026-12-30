"""Record exactly what Uri sends to OpenAI's image models, so another image model can be tried on the
very same request (same instructions, same product photos, same size) and the two compared side by side.

Off unless a switch file exists in this environment's media bucket:

    s3://$S3_MEDIA_BUCKET/image-capture/switch.json   {"on": true, "until": "<ISO time>", "max": 20}

It turns itself off at "until", and each server process records at most "max" requests. Each request
goes to image-capture/runs/<time>-<id>/: request.json (endpoint, model, prompt, size, quality and the
other settings), in-<n>.<ext> (every image sent in) and out-<n>.png (what OpenAI returned). Saving
happens in the background and can never fail or slow the image the customer is waiting for.
Meant for staging tests; on any environment without the switch file it does nothing.
"""
from __future__ import annotations

import base64
import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

SWITCH_KEY = "image-capture/switch.json"
RUNS = "image-capture/runs/"
CHECK_EVERY = 60            # seconds between reads of the switch file

_state: dict[str, Any] = {"at": -1e9, "on": False, "max": 0}
_saved = 0
_lock = threading.Lock()
# Settings copied as they were sent; images are saved as files, everything else is ignored.
_KEEP = ("model", "prompt", "size", "quality", "background", "input_fidelity", "n", "output_format",
         "output_compression", "moderation", "style")


def _s3():
    from app.utils import s3_upload
    return s3_upload._s3_client, s3_upload._S3_BUCKET


def _switch_on() -> bool:
    now = time.monotonic()
    if now - _state["at"] < CHECK_EVERY:
        return bool(_state["on"])
    on, most = False, 0
    try:
        s3, bucket = _s3()
        if bucket:
            doc = json.loads(s3.get_object(Bucket=bucket, Key=SWITCH_KEY)["Body"].read())
            until = datetime.fromisoformat(str(doc.get("until")).replace("Z", "+00:00"))
            if until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
            on = bool(doc.get("on")) and until > datetime.now(timezone.utc)
            most = int(doc.get("max") or 0)
    except Exception:           # no switch file (the normal case), or one we can't read: off
        on = False
    _state.update(at=now, on=on, max=most)
    return on


def _bytes_of(item: Any) -> Optional[bytes]:
    """The bytes of one image as the OpenAI SDK accepts it, without using up a stream it still has to send."""
    try:
        if isinstance(item, (bytes, bytearray)):
            return bytes(item)
        if isinstance(item, tuple) and len(item) >= 2:
            return _bytes_of(item[1])
        if hasattr(item, "read"):
            pos = item.tell() if hasattr(item, "tell") else None
            data = item.read()
            if pos is not None:
                item.seek(pos)
            return data if isinstance(data, (bytes, bytearray)) else None
        if isinstance(item, (str, os.PathLike)) and os.path.isfile(item):
            with open(item, "rb") as f:
                return f.read()
    except Exception:
        return None
    return None


def snapshot(kwargs: dict, endpoint: str) -> Optional[dict]:
    """What is about to be sent, when capturing is on; None otherwise. Never raises."""
    try:
        if not _switch_on():
            return None
        with _lock:
            if _state["max"] and _saved >= _state["max"]:
                return None
        images = kwargs.get("image")
        # One image may itself be a tuple (filename, data, type); several come as a list.
        images = images if isinstance(images, list) else ([images] if images is not None else [])
        return {"endpoint": endpoint,
                "request": {k: kwargs[k] for k in _KEEP if k in kwargs and isinstance(kwargs[k], (str, int, float, bool))},
                "images": [b for b in (_bytes_of(i) for i in images) if b],
                "mask": _bytes_of(kwargs["mask"]) if kwargs.get("mask") is not None else None}
    except Exception:
        return None


def save(snap: Optional[dict], response: Any, seconds: float) -> None:
    """Store the request and OpenAI's answer in the background."""
    if snap:
        threading.Thread(target=_save, args=(snap, response, seconds), daemon=True).start()


def _ext(data: bytes) -> str:
    return "png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "jpg" if data[:3] == b"\xff\xd8\xff" else \
        "webp" if data[8:12] == b"WEBP" else "bin"


def _save(snap: dict, response: Any, seconds: float) -> None:
    global _saved
    try:
        s3, bucket = _s3()
        if not bucket:
            return
        outputs = [base64.b64decode(d.b64_json) for d in (getattr(response, "data", None) or [])
                   if getattr(d, "b64_json", None)]
        usage = getattr(response, "usage", None)
        usage = usage.model_dump() if hasattr(usage, "model_dump") else None
        run = f"{RUNS}{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}/"
        meta = {**snap["request"], "endpoint": snap["endpoint"], "seconds": round(seconds, 1), "usage": usage,
                "inputs": [], "outputs": [], "mask": None, "at": datetime.now(timezone.utc).isoformat()}
        for i, data in enumerate(snap["images"]):
            key = f"{run}in-{i}.{_ext(data)}"
            s3.put_object(Bucket=bucket, Key=key, Body=data)
            meta["inputs"].append(key)
        if snap.get("mask"):
            meta["mask"] = f"{run}mask.{_ext(snap['mask'])}"
            s3.put_object(Bucket=bucket, Key=meta["mask"], Body=snap["mask"])
        for i, data in enumerate(outputs):
            key = f"{run}out-{i}.{_ext(data)}"
            s3.put_object(Bucket=bucket, Key=key, Body=data)
            meta["outputs"].append(key)
        s3.put_object(Bucket=bucket, Key=f"{run}request.json", Body=json.dumps(meta, indent=1).encode(),
                      ContentType="application/json")
        with _lock:
            _saved += 1
    except Exception as e:      # a test aid must never disturb the real image
        print(f"[image-capture] not saved: {type(e).__name__}: {str(e)[:160]}", flush=True)
