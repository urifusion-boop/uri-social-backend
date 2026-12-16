"""Which model makes Uri's pictures: Seedream 5.5 first, GPT as the automatic backup.

Every picture Uri asks OpenAI for (Create, regenerate, edit, Jane's ads, the visual engine) passes through
app/core/ai_models.py, and that wrapper asks here first: Seedream is always the main model. If Seedream
makes the picture, the caller gets an OpenAI-shaped answer (data[0].b64_json, at the exact size it asked
for), so nothing after it changes: logo, labels and cropping all run as before. If not, the same request
goes to GPT, unchanged (Sunburst for edits, Flare for new pictures).

GPT makes the picture, without trying Seedream, when:
- there is no OpenRouter key on this server (Seedream starts by itself once the key is stored);
- the caller said GPT only (video frames: frames of one video must match each other);
- the request is something Seedream can't do: a mask ("paint only here"), a transparent background,
  more than one picture at a time, or more than 10 reference pictures;
- Seedream failed 3 times in a row (it is skipped for 5 minutes), or OpenRouter is out of credit
  (skipped for an hour, and the team is told).

Seedream failing on one request (an error, no answer within 45 s, or its safety filter refusing it, e.g.
a model smoking) sends that request to GPT.

The logo corner: the app tells the model to keep the Brand Playbook's logo corner plain, because the real
logo is pasted there afterwards (ImageContentService.build_logo_space_note). Seedream sometimes puts the
headline there anyway, and the logo then lands on the text. So when the prompt names a logo corner and
Seedream's picture has something in it, Seedream makes the picture once more; if the corner is still
not plain, GPT makes it. The logo itself never moves from where the brand put it.

Every picture is recorded (which model made it, how long it took, its cost, why GPT was used) under
image-lab/engine-log/<day>/ for the page's panel.
"""
from __future__ import annotations

import base64
import io
import json
import re
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any

LOG = "image-lab/engine-log/"
TIMEOUT = 45                  # seconds Seedream gets before GPT takes over
FAILS_TO_PAUSE = 3
PAUSE = 5 * 60
NO_CREDIT_PAUSE = 60 * 60

# Video stays on GPT for now: frames of one video must match each other, and video hasn't been tested
# with Seedream. Any picture asked for from the video code (a file named video_*.py, e.g.
# video_creative_service.py, video_storyboard_service.py, video_production_service.py) goes straight to
# GPT. Read from the call stack, so the video code itself needs no change; when video is ready for
# Seedream, set VIDEO_ON_SEEDREAM = True.
VIDEO_ON_SEEDREAM = False
_VIDEO_CODE = re.compile(r"(^|/)video_[^/]*\.py$")
_gpt_only: ContextVar[bool] = ContextVar("image_engine_gpt_only", default=False)


def from_video(frame=None) -> bool:
    """True when this picture is being made by the video code (anywhere up the call stack)."""
    f = frame or sys._getframe(1)
    while f is not None:
        if _VIDEO_CODE.search(f.f_code.co_filename.replace("\\", "/")):
            return True
        f = f.f_back
    return False


def _video(frame=None) -> bool:
    return not VIDEO_ON_SEEDREAM and (_gpt_only.get() or from_video(frame))


_state: dict[str, Any] = {"fails": 0, "paused_until": 0.0, "pause_reason": "",
                          "alerted_at": None}
_lock = threading.Lock()


@contextmanager
def gpt_only():
    """Pictures made inside this block come from GPT."""
    token = _gpt_only.set(True)
    try:
        yield
    finally:
        _gpt_only.reset(token)


def _s3():
    from app.utils import s3_upload
    return s3_upload._s3_client, s3_upload._S3_BUCKET


def seedream_is_main() -> bool:
    """True wherever Seedream can be used, i.e. this server has the OpenRouter key. Blocking at most
    once every ten minutes (the key is cached), so call it from a worker thread."""
    try:
        from app.core import seedream
        return bool(seedream.key_now())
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
    if _video(sys._getframe(1)):
        return "video"
    from app.core import image_twin
    if image_twin.skip.get():
        return "image_test"           # the Image test page's own GPT side must be GPT
    if not seedream_is_main():
        return "no_key"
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


# The app's logo-corner instruction, as both of its prompt writers word it
# (ImageContentService.build_logo_space_note and the default path in _generate_platform_image):
# "KEEP THE TOP-LEFT CORNER PLAIN: ... (about 18% width × 18% height)".
_LOGO_NOTE = re.compile(
    r"KEEP THE (TOP|BOTTOM)-(LEFT|RIGHT|CENTER)(?: CORNER)? PLAIN.*?about (\d+)% width \S (\d+)% height", re.S)
# How busy the logo's area may be (variance of the Laplacian: sharp detail such as letters scores high).
# Measured on staging posts over the logo's own area: plain corners 1 to 5, a headline under the logo 230 to 876.
LOGO_BUSY = 150.0
LOGO_TRIES = 2
# The logo's width as a share of the picture's width, from the share the instruction gives (logo + 2%,
# rounded down by the app: medium comes out as 13): ImageContentService's small/medium/large = 8/12/16%.
_LOGO_WIDTH = {10: 0.08, 13: 0.12, 14: 0.12, 18: 0.16}
# The logo's height to width. The brand's logo isn't known here; most are wider than tall.
LOGO_ASPECT = 0.75


def logo_spot(prompt: Any):
    """(position, logo width as a share of the picture's width) the prompt keeps plain for the logo, or None."""
    m = _LOGO_NOTE.search(prompt if isinstance(prompt, str) else "")
    if not m:
        return None
    share = int(m.group(3))
    return f"{m.group(1).lower()}_{m.group(2).lower()}", _LOGO_WIDTH.get(share, max(share - 2, 1) / 100)


def logo_spot_busyness(picture: bytes, spot) -> float:
    """How much detail is where the logo will go, about 0 for plain background. The area is the one
    ImageContentService._compute_logo_badge_geometry gives the logo: its size is a share of the picture's
    width (so on a wide LinkedIn picture it reaches a quarter of the way down), plus the edge margin."""
    import cv2
    import numpy as np
    from PIL import Image

    position, share = spot
    grey = np.array(Image.open(io.BytesIO(picture)).convert("L"))
    h, w = grey.shape
    logo_w = share * w
    edge, pad = max(20, w * 0.03), max(5, w * 0.005)
    box_w = min(w, int(logo_w + 2 * pad + (0 if position.endswith("center") else edge)))
    box_h = min(h, int(logo_w * LOGO_ASPECT + 2 * pad + edge))
    x = 0 if position.endswith("left") else (w - box_w if position.endswith("right") else (w - box_w) // 2)
    y = 0 if position.startswith("top") else h - box_h
    return float(cv2.Laplacian(grey[y:y + box_h, x:x + box_w], cv2.CV_64F).var())


def try_seedream(kwargs: dict, endpoint: str):
    """The picture from Seedream, as OpenAI would have returned it, or (None, reason) for GPT to make it.
    Blocking: called where OpenAI's own call would block. Never raises."""
    reason = why_gpt(kwargs)
    if reason:
        gpt_used(endpoint, reason)
        return None, reason
    from app.core import image_capture, seedream
    start = time.monotonic()
    spot = logo_spot(kwargs.get("prompt"))
    spent, tries, busy = 0.0, 0, None
    try:
        images = [b for b in (image_capture._bytes_of(i) for i in _images(kwargs)) if b]
        while True:
            tries += 1
            out = seedream.generate_sync(kwargs["prompt"], images, kwargs.get("size"), timeout=TIMEOUT)
            spent += seedream.expected_cost(len(images)) if out.get("cost") is None else round(out["cost"] * (1 + seedream.FEE), 4)
            picture = _fit(out["image"], kwargs.get("size"), str(kwargs.get("output_format") or "png"))
            if not spot:
                break
            busy = round(logo_spot_busyness(picture, spot), 1)
            if busy <= LOGO_BUSY:
                break
            print(f"[image-engine] Seedream put something in the {spot[0]} logo corner (busyness {busy}), "
                  f"try {tries} of {LOGO_TRIES}", flush=True)
            if tries >= LOGO_TRIES:
                _worked()  # Seedream answered; this isn't a failure for the pause count
                record({"engine": "gpt", "endpoint": endpoint, "reason": "logo_corner", "tries": tries,
                        "logo_busyness": busy, "seedream_cost": round(spent, 4),
                        "seedream_seconds": round(time.monotonic() - start, 1), "references": len(images)})
                return None, "logo_corner"
    except Exception as e:
        reason = _failed(e)
        print(f"[image-engine] Seedream failed ({reason}), GPT makes this picture: {type(e).__name__}: "
              f"{str(e)[:160]}", flush=True)
        record({"engine": "gpt", "endpoint": endpoint, "reason": reason, "seedream_seconds":
                round(time.monotonic() - start, 1), "references": len(_images(kwargs)),
                **({"seedream_cost": round(spent, 4)} if spent else {})})
        return None, reason
    _worked()
    record({"engine": "seedream", "endpoint": endpoint, "seconds": round(time.monotonic() - start, 1),
            "cost": round(spent, 4), "references": len(images), "size": kwargs.get("size"),
            **({"tries": tries} if tries > 1 else {}), **({"logo_busyness": busy} if busy is not None else {})})
    return _response(picture), ""


async def try_seedream_async(kwargs: dict, endpoint: str):
    """try_seedream() for OpenAI's async client, run in a worker thread so the event loop never waits."""
    import asyncio
    import contextvars
    # Checked here, where the video code's own coroutine is still on the call stack.
    if _video(sys._getframe(1)):
        return None, "video"
    ctx = contextvars.copy_context()
    return await asyncio.get_running_loop().run_in_executor(None, ctx.run, try_seedream, kwargs, endpoint)


# Reasons that aren't news (no key on this server, video, the Image test page): not worth a log line each.
_QUIET = {"no_key", "video", "image_test"}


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
        # Includes Seedream pictures that were made and then not used (logo corner not plain, two tries).
        "seedream_cost": round(sum(float(r.get("cost") or 0) for r in made)
                               + sum(float(r.get("seedream_cost") or 0) for r in fell), 4),
        "seedream_retries": sum(1 for r in rows if (r.get("tries") or 1) > 1),
        "seedream_median_seconds": secs[len(secs) // 2] if secs else None,
        "recent": sorted(rows, key=lambda r: r.get("at", ""), reverse=True)[:20],
    }


def status() -> dict:
    return {"main": "seedream" if seedream_is_main() else "gpt", "paused": paused(), "timeout_seconds": TIMEOUT}
