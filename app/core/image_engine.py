"""Which model makes Uri's pictures: Seedream 5.5 first, GPT as the automatic backup.

Every picture Uri asks OpenAI for (Create, regenerate, edit, Jane's ads, the visual engine) passes through
app/core/ai_models.py. When Seedream is the main image model, that wrapper asks here first. If Seedream
makes the picture, the caller gets an OpenAI-shaped answer (data[0].b64_json, at the exact size it asked
for), so nothing after it changes: logo, labels and cropping all run as before. If not, the same request
goes to GPT, unchanged (Sunburst for edits, Flare for new pictures).

GPT makes the picture, without trying Seedream, when:
- Seedream isn't the main model (the switch below), or there is no OpenRouter key on this server;
- the caller said GPT only (video frames: frames of one video must match each other);
- the request is something Seedream can't do: a mask ("paint only here"), a transparent background,
  more than one picture at a time, or more than 10 reference pictures;
- Seedream failed 3 times in a row (it is skipped for 5 minutes), or OpenRouter is out of credit
  (skipped for an hour, and the team is told).

Seedream failing on one request (an error, no answer within 45 s, or its safety filter refusing it, e.g.
a model smoking) sends that request to GPT.

The switch is a file in this environment's media bucket, flipped from the admin Image test page:

    s3://$S3_MEDIA_BUCKET/image-lab/engine-switch.json   {"main": "seedream" | "gpt"}

Every picture is recorded (which model made it, how long it took, its cost, why GPT was used) under
image-lab/engine-log/<day>/ for the page's panel.
"""
from __future__ import annotations

import base64
import io
import json
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Optional

SWITCH_KEY = "image-lab/engine-switch.json"
LOG = "image-lab/engine-log/"
CHECK_EVERY = 30              # seconds between reads of the switch file
TIMEOUT = 45                  # seconds Seedream gets before GPT takes over
FAILS_TO_PAUSE = 3
PAUSE = 5 * 60
NO_CREDIT_PAUSE = 60 * 60

# Set by callers whose pictures must come from GPT (video frames). The header form survives the
# worker threads those calls run in: pass extra_headers=image_engine.GPT_ONLY to images.edit/generate.
_gpt_only: ContextVar[bool] = ContextVar("image_engine_gpt_only", default=False)
GPT_ONLY_HEADER = "X-Uri-Image-Engine"
GPT_ONLY = {GPT_ONLY_HEADER: "gpt"}

_state: dict[str, Any] = {"at": -1e9, "main": "gpt", "fails": 0, "paused_until": 0.0, "pause_reason": "",
                          "alerted_at": None}
_lock = threading.Lock()


@contextmanager
def gpt_only():
    """Pictures made inside this block come from GPT whatever the switch says."""
    token = _gpt_only.set(True)
    try:
        yield
    finally:
        _gpt_only.reset(token)


def _s3():
    from app.utils import s3_upload
    return s3_upload._s3_client, s3_upload._S3_BUCKET


def read_switch() -> dict:
    try:
        s3, bucket = _s3()
        doc = json.loads(s3.get_object(Bucket=bucket, Key=SWITCH_KEY)["Body"].read()) if bucket else {}
        return {"main": "seedream" if doc.get("main") == "seedream" else "gpt", "by": doc.get("by", ""),
                "set_at": doc.get("set_at")}
    except Exception:
        return {"main": "gpt", "by": "", "set_at": None}


def write_switch(main: str, by: str) -> dict:
    s3, bucket = _s3()
    doc = {"main": "seedream" if main == "seedream" else "gpt", "by": by,
           "set_at": datetime.now(timezone.utc).isoformat()}
    s3.put_object(Bucket=bucket, Key=SWITCH_KEY, Body=json.dumps(doc).encode(), ContentType="application/json")
    _state["at"] = -1e9         # this process sees the change at once
    with _lock:
        _state.update(fails=0, paused_until=0.0, pause_reason="")
    return doc


def main_model() -> str:
    """"seedream" or "gpt", as the switch says (re-read every 30 s)."""
    now = time.monotonic()
    if now - _state["at"] >= CHECK_EVERY:
        _state.update(at=now, main=read_switch()["main"])
    return _state["main"]


def seedream_is_main() -> bool:
    try:
        return main_model() == "seedream"
    except Exception:
        return False


def paused() -> str:
    """Why Seedream is being skipped for now ("" when it isn't)."""
    with _lock:
        if _state["paused_until"] and time.monotonic() < _state["paused_until"]:
            return _state["pause_reason"]
        return ""


def why_gpt(kwargs: dict) -> str:
    """Why this request goes straight to GPT; "" when Seedream should try it."""
    if _gpt_only.get() or (kwargs.get("extra_headers") or {}).get(GPT_ONLY_HEADER) == "gpt":
        return "video"
    from app.core import image_twin
    if image_twin.skip.get():
        return "image_test"           # the Image test page's own GPT side must be GPT
    if not seedream_is_main():
        return "switched_off"
    if kwargs.get("mask") is not None:
        return "mask"
    if str(kwargs.get("background") or "").lower() == "transparent":
        return "transparent"
    if int(kwargs.get("n") or 1) != 1:
        return "several_pictures"
    prompt = kwargs.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return "no_prompt"
    from app.core import seedream
    if len(_images(kwargs)) > seedream.MAX_REFERENCES:
        return "too_many_references"
    return paused()


def _images(kwargs: dict) -> list:
    images = kwargs.get("image")
    return images if isinstance(images, list) else ([images] if images is not None else [])


def _fit(png: bytes, size: Any, fmt: str) -> bytes:
    """Seedream's picture at exactly the size GPT was asked for (cut to the shape, then scaled), in the
    format the caller asked for. "auto" or an unreadable size keeps Seedream's own size."""
    from PIL import Image
    img = Image.open(io.BytesIO(png))
    try:
        w, h = (int(x) for x in str(size).lower().split("x"))
    except (TypeError, ValueError):
        w = h = 0
    if w > 0 and h > 0 and img.size != (w, h):
        iw, ih = img.size
        if iw * h > ih * w:               # too wide: trim the sides
            nw = round(ih * w / h)
            img = img.crop(((iw - nw) // 2, 0, (iw - nw) // 2 + nw, ih))
        elif iw * h < ih * w:             # too tall: trim top and bottom
            nh = round(iw * h / w)
            img = img.crop((0, (ih - nh) // 2, iw, (ih - nh) // 2 + nh))
        img = img.resize((w, h), Image.LANCZOS)
    fmt = (fmt or "png").lower()
    out = io.BytesIO()
    if fmt in ("jpeg", "jpg"):
        img.convert("RGB").save(out, "JPEG", quality=92)
    elif fmt == "webp":
        img.save(out, "WEBP", quality=92)
    else:
        img.save(out, "PNG")
    return out.getvalue()


def _response(picture: bytes):
    from openai.types import ImagesResponse
    from openai.types.image import Image
    return ImagesResponse(created=int(time.time()), data=[Image(b64_json=base64.b64encode(picture).decode())])


def _failed(error: Exception) -> str:
    """Note a Seedream failure; returns the reason recorded with the picture."""
    from app.core.seedream import SeedreamError
    status = getattr(error, "status", 0) if isinstance(error, SeedreamError) else 0
    text = str(error).lower()
    if status == 402 or "insufficient credit" in text or "more credits" in text or "insufficient_quota" in text:
        with _lock:
            _state.update(paused_until=time.monotonic() + NO_CREDIT_PAUSE, pause_reason="out_of_credit", fails=0)
            # None = never told (monotonic time can be small on a freshly started machine)
            tell = _state["alerted_at"] is None or time.monotonic() - _state["alerted_at"] > NO_CREDIT_PAUSE
            if tell:
                _state["alerted_at"] = time.monotonic()
        if tell:
            _alert_out_of_credit()
        return "out_of_credit"
    if status in (400, 403) and ("block" in text or "safety" in text or "moderat" in text or "policy" in text):
        return "refused"                  # about this request, not Seedream being down
    with _lock:
        _state["fails"] += 1
        if _state["fails"] >= FAILS_TO_PAUSE:
            _state.update(paused_until=time.monotonic() + PAUSE, pause_reason="failing", fails=0)
    return "timeout" if "timeout" in text or "readtimeout" in text else "error"


def _worked() -> None:
    with _lock:
        _state["fails"] = 0


def _alert_out_of_credit() -> None:
    print("[image-engine] OpenRouter is out of credit: GPT makes every picture until it is topped up.", flush=True)
    try:
        import asyncio
        from app.services.AIService import _alert_openai_out_of_credit  # the platform's AI-credit alert
        threading.Thread(target=lambda: asyncio.run(_alert_openai_out_of_credit(
            "OpenRouter (Seedream) is out of credit: pictures fall back to GPT until it is topped up.")),
            daemon=True).start()
    except Exception:
        pass


def try_seedream(kwargs: dict, endpoint: str):
    """The picture from Seedream, as OpenAI would have returned it, or (None, reason) for GPT to make it.
    Blocking: called where OpenAI's own call would block. Never raises."""
    reason = why_gpt(kwargs)
    if reason:
        gpt_used(endpoint, reason)
        return None, reason
    from app.core import image_capture, seedream
    start = time.monotonic()
    try:
        images = [b for b in (image_capture._bytes_of(i) for i in _images(kwargs)) if b]
        out = seedream.generate_sync(kwargs["prompt"], images, kwargs.get("size"), timeout=TIMEOUT)
        picture = _fit(out["image"], kwargs.get("size"), str(kwargs.get("output_format") or "png"))
    except Exception as e:
        reason = _failed(e)
        print(f"[image-engine] Seedream failed ({reason}), GPT makes this picture: {type(e).__name__}: "
              f"{str(e)[:160]}", flush=True)
        record({"engine": "gpt", "endpoint": endpoint, "reason": reason, "seedream_seconds":
                round(time.monotonic() - start, 1), "references": len(_images(kwargs))})
        return None, reason
    _worked()
    record({"engine": "seedream", "endpoint": endpoint, "seconds": out.get("seconds"),
            "cost": seedream.expected_cost(len(images)) if out.get("cost") is None else round(out["cost"] * (1 + seedream.FEE), 4),
            "references": len(images), "size": kwargs.get("size")})
    return _response(picture), ""


async def try_seedream_async(kwargs: dict, endpoint: str):
    """try_seedream() for OpenAI's async client, without blocking the event loop."""
    reason = why_gpt(kwargs)
    if reason:
        gpt_used(endpoint, reason)
        return None, reason
    import asyncio
    import contextvars
    ctx = contextvars.copy_context()
    return await asyncio.get_running_loop().run_in_executor(None, ctx.run, try_seedream, kwargs, endpoint)


# Reasons that are just "the switch is off": not worth a log line each.
_QUIET = {"switched_off", "video", "image_test"}


def record(row: dict) -> None:
    """Keep one line per picture for the page's panel, in the background. Never raises."""
    if row.get("engine") == "gpt" and row.get("reason") in _QUIET:
        return
    row = {**row, "at": datetime.now(timezone.utc).isoformat()}

    def put():
        try:
            s3, bucket = _s3()
            if bucket:
                key = f"{LOG}{row['at'][:10]}/{row['at'][11:19].replace(':', '')}-{uuid.uuid4().hex[:6]}.json"
                s3.put_object(Bucket=bucket, Key=key, Body=json.dumps(row).encode(), ContentType="application/json")
        except Exception:
            pass
    threading.Thread(target=put, daemon=True).start()


def gpt_used(endpoint: str, reason: str) -> None:
    """GPT made a picture Seedream could have been asked for (recorded only while Seedream is main)."""
    if reason and reason not in _QUIET:
        record({"engine": "gpt", "endpoint": endpoint, "reason": reason, "after_seedream": False})


def summary(days: int = 1) -> dict:
    """Pictures made today (UTC): by which model, fallbacks by reason, Seedream spend and speed."""
    s3, bucket = _s3()
    rows: list[dict] = []
    today = datetime.now(timezone.utc).date()
    from datetime import timedelta
    for d in range(days):
        prefix = f"{LOG}{(today - timedelta(days=d)).isoformat()}/"
        token = None
        while True:
            kw = {"Bucket": bucket, "Prefix": prefix, **({"ContinuationToken": token} if token else {})}
            page = s3.list_objects_v2(**kw)
            for o in page.get("Contents") or []:
                try:
                    rows.append(json.loads(s3.get_object(Bucket=bucket, Key=o["Key"])["Body"].read()))
                except Exception:
                    pass
            if not page.get("IsTruncated") or len(rows) > 2000:
                break
            token = page.get("NextContinuationToken")
    made = [r for r in rows if r.get("engine") == "seedream"]
    fell = [r for r in rows if r.get("engine") == "gpt"]
    reasons: dict[str, int] = {}
    for r in fell:
        reasons[r.get("reason") or "error"] = reasons.get(r.get("reason") or "error", 0) + 1
    secs = sorted(float(r["seconds"]) for r in made if r.get("seconds") is not None)
    return {
        "pictures": len(rows), "seedream": len(made), "gpt": len(fell), "gpt_reasons": reasons,
        "seedream_cost": round(sum(float(r.get("cost") or 0) for r in made), 4),
        "seedream_median_seconds": secs[len(secs) // 2] if secs else None,
        "recent": sorted(rows, key=lambda r: r.get("at", ""), reverse=True)[:20],
    }


def status() -> dict:
    sw = read_switch()
    return {"main": sw["main"], "set_by": sw["by"], "set_at": sw["set_at"], "paused": paused(),
            "timeout_seconds": TIMEOUT}
