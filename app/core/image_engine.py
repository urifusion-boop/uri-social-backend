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
not plain, GPT makes it. The logo itself never moves from where the brand put it, and nothing is drawn
behind it: Seedream is told the logo's colour instead, so the background there suits it.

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
# Edit Image ("Describe Edit", Edit Text, logo moves that redraw) stays on GPT too: GPT changes the picture
# it is given, while Seedream draws a new one from it, so "make the background blue" could come back as a
# different picture. Same call-stack check as video. tests/test_image_engine_fixes.py fails if a new file
# that makes video or edit pictures doesn't match one of these patterns.
EDIT_ON_SEEDREAM = False
_EDIT_CODE = re.compile(r"(^|/)image_editing_service\.py$")
_gpt_only: ContextVar[bool] = ContextVar("image_engine_gpt_only", default=False)


def _called_from(pattern, frame) -> bool:
    f = frame
    while f is not None:
        if pattern.search(f.f_code.co_filename.replace("\\", "/")):
            return True
        f = f.f_back
    return False


def from_video(frame=None) -> bool:
    """True when this picture is being made by the video code (anywhere up the call stack)."""
    return _called_from(_VIDEO_CODE, frame or sys._getframe(1))


def from_edit(frame=None) -> bool:
    """True when this picture is an edit of an existing post picture (Edit Image)."""
    return _called_from(_EDIT_CODE, frame or sys._getframe(1))


def _video(frame=None) -> bool:
    return not VIDEO_ON_SEEDREAM and (_gpt_only.get() or from_video(frame))


def _gpt_code(frame) -> str:
    """"video" or "edit" when the calling code stays on GPT, else ""."""
    if _video(frame):
        return "video"
    if not EDIT_ON_SEEDREAM and from_edit(frame):
        return "edit_image"
    return ""


# What the picture is for, set by the post code (ImageContentService / _generate_image_bg) with job():
# the platform (TikTok puts the logo lower) and, for a carousel, which carousel and slide.
_job: ContextVar[dict] = ContextVar("image_engine_job", default={})


@contextmanager
def job(platform: str | None = None, carousel_id: str | None = None, slide_index: int | None = None,
        logo_url: str | None = None):
    """Pictures made inside this block are for this platform / carousel slide."""
    token = _job.set({"platform": (platform or "").strip().lower(), "carousel_id": carousel_id,
                      "slide_index": slide_index, "logo_url": logo_url})
    try:
        yield
    finally:
        _job.reset(token)


def set_job(platform: str | None = None, carousel_id: str | None = None, slide_index: int | None = None,
            logo_url: str | None = None) -> None:
    """job() for a coroutine that makes its pictures itself (its own context, so nothing to undo).
    Slide 1's task calls this before its first await, so its carousel is known before any later slide
    asks for it; a later slide made on its own (one slide regenerated) finds no carousel and doesn't wait."""
    _job.set({"platform": (platform or "").strip().lower(), "carousel_id": carousel_id, "slide_index": slide_index,
              "logo_url": logo_url})
    if carousel_id and slide_index == 0:
        with _slides_lock:
            old = _slides.get(carousel_id)
            if old is not None and old["done"].is_set():
                _slides.pop(carousel_id, None)    # a new run of this carousel starts fresh
        _carousel(carousel_id)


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
    code = _gpt_code(sys._getframe(1))
    if code:
        return code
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


# On TikTok the app pastes a top logo 14% down, below TikTok's own search bar
# (ImageContentService._TIKTOK_LOGO_TOP_INSET), so that is where to look.
TIKTOK_LOGO_TOP = 0.14


def _spot_box(w: int, h: int, spot, platform: str = "", gap: float = 0.0, aspect: float = LOGO_ASPECT):
    """(x, y, width, height) of where the logo goes, with its edge margin and `gap` pixels round it. The
    area is the one ImageContentService._compute_logo_badge_geometry gives the logo: its size is a share of
    the picture's width (so on a wide LinkedIn picture it reaches a quarter of the way down)."""
    position, share = spot
    logo_w = share * w
    edge, pad = max(20, w * 0.03), max(5, w * 0.005)
    box_w = min(w, int(logo_w + 2 * pad + gap + (gap if position.endswith("center") else edge)))
    box_h = min(h, int(logo_w * aspect + 2 * pad + gap + edge))
    x = 0 if position.endswith("left") else (w - box_w if position.endswith("right") else (w - box_w) // 2)
    y = 0 if position.startswith("top") else h - box_h
    if platform == "tiktok" and position.startswith("top"):
        y = min(h - box_h, max(0, int(h * TIKTOK_LOGO_TOP - pad - gap)))
    return x, y, box_w, box_h


def logo_spot_busyness(picture: bytes, spot, platform: str = "") -> float:
    """How much detail is where the logo will go, about 0 for plain background."""
    import cv2
    import numpy as np
    from PIL import Image

    grey = np.array(Image.open(io.BytesIO(picture)).convert("L"))
    x, y, w, h = _spot_box(grey.shape[1], grey.shape[0], spot, platform)
    return float(cv2.Laplacian(grey[y:y + h, x:x + w], cv2.CV_64F).var())


# The check above averages over the whole area, so a small sign or a few letters under one part of the logo
# get lost in the plain rest (a framed sign under the logo scored 79 on 21 Dec 2026). So the area, with a
# little room round it, is also looked at in 16 parts: the busiest part's share of hard edges. Measured on
# saved pictures: plain wall 0 to 0.02, cloth, blur and soft light up to 0.23, letters, faces, signs 0.3 to 0.5.
LOGO_TOUCH = 0.25


def logo_spot_touched(picture: bytes, spot, platform: str = "", aspect: float = LOGO_ASPECT) -> float:
    """How much of the busiest sixteenth of the logo's area is hard edges (0 plain, 0.3 and up something there)."""
    import cv2
    import numpy as np
    from PIL import Image

    grey = np.array(Image.open(io.BytesIO(picture)).convert("L"))
    width = grey.shape[1]
    x, y, w, h = _spot_box(width, grey.shape[0], spot, platform, gap=spot[1] * width * 0.12, aspect=aspect)
    a = cv2.GaussianBlur(grey[y:y + h, x:x + w], (0, 0), max(0.6, width / 1400))
    step = np.hypot(cv2.Sobel(a, cv2.CV_64F, 1, 0), cv2.Sobel(a, cv2.CV_64F, 0, 1)) / 4 * width / 1080 > 14
    return float(max(part.mean() for row in np.array_split(step, 4, axis=0) for part in np.array_split(row, 4, axis=1)))


_logos: dict[str, tuple[float, Any]] = {}


def _logo(url: str | None):
    """The brand's logo as the app pastes it, or None when it can't be read (the picture is then made
    without knowing its colour). Kept ten minutes. Blocking."""
    if not url:
        return None
    now = time.monotonic()
    kept = _logos.get(url)
    if kept and now - kept[0] < 600:
        return kept[1]
    logo = None
    try:
        import requests
        from app.agents.social_media_manager.services.image_content_service import ImageContentService
        r = requests.get(url, timeout=6)
        r.raise_for_status()
        logo = ImageContentService.open_logo(r.content)
        logo.thumbnail((400, 400))
    except Exception as e:
        print(f"[image-engine] logo not readable for its colour: {type(e).__name__}", flush=True)
    if len(_logos) > 200:
        _logos.clear()
    _logos[url] = (now, logo)
    return logo


def logo_colour_note(logo: Any) -> str:
    """Tells Seedream what colour the logo is, so the background it draws there lets the logo show."""
    import numpy as np
    from app.agents.social_media_manager.services.image_content_service import ImageContentService as S
    a = np.asarray(logo.convert("RGBA"))
    solid = a[..., 3] > 128
    if solid.sum() < 10 or solid.mean() > 0.97:        # on its own coloured card: shows on anything
        return ""
    r, g, b = (int(v) for v in np.median(a[..., :3][solid], axis=0))
    tone = "light" if S._contrast((r, g, b), (250, 248, 245)) >= 3 else "dark"
    return (f"\n\nLOGO COLOUR: the logo added there is mostly #{r:02X}{g:02X}{b:02X} and has no background of its own. "
            f"Let the scene itself be naturally {tone} and plain in that spot, never close to the logo's colour, "
            f"so the logo is easy to see. Do not draw a box, patch, panel or logo there.")


def logo_shows(picture: bytes, logo: Any, spot, platform: str = "") -> bool:
    """False when the logo would melt into the picture where the app is going to paste it."""
    from PIL import Image
    from app.agents.social_media_manager.services.image_content_service import ImageContentService as S
    img = Image.open(io.BytesIO(picture)).convert("RGB")
    x, y, _, _, w, h = S._compute_logo_badge_geometry(img.width, img.height, logo.size, spot[1], spot[0], platform)
    pad = max(5, int(img.width * 0.005))
    return S.logo_contrast(img, logo.resize((max(1, w), max(1, h))), x + pad, y + pad) >= S.LOGO_MIN_CONTRAST


def try_again_note(spot, faint: bool = False) -> str:
    """Added to the second try, so Seedream knows what was wrong with its first picture."""
    where = spot[0].replace("_", " ")
    what = ("the background there was too close to the logo's own colour" if faint else
            "something with hard edges (words, a person, an object, a pattern) was there")
    return (f"\n\nIMPORTANT: an earlier picture was turned down because of its {where} corner: {what}. Compose the "
            f"scene so that corner, about {round(spot[1] * 100) + 8}% of the width, is one calm, even surface such as "
            f"open wall, floor, sky or soft shade, blending naturally into the scene.")


# Seedream likes to fill a scene with its own lettering: a made-up shop name on a shirt, a sign on the wall.
WORDS_NOTE = ("\n\nWORDS IN THE PICTURE: the only words anywhere are the ones this brief asks for, plus what is "
              "already printed on a product in the reference photos. Add no extra line, tagline or small print of "
              "your own, and no long dashes. Never make up a business, shop, brand or "
              "person's name, a slogan or a logo. Clothes, aprons and caps are plain, with no name badge. Walls, "
              "shop fronts, boards, frames, boxes, bags and vehicles carry no lettering: leave signs and posters "
              "out of the scene instead of writing something on them.")


def unpadded(data: bytes) -> bytes:
    """A reference picture without the see-through border the app pads it with to fit GPT's size
    (ImageContentService._resize_contain_pad). GPT reads see-through as "fill this in"; Seedream draws
    it as white bands. Pictures with no see-through border come back unchanged."""
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(data))
        if img.mode not in ("RGBA", "LA", "PA") and not (img.mode == "P" and "transparency" in img.info):
            return data
        img = img.convert("RGBA")
        box = img.getchannel("A").point(lambda a: 255 if a > 8 else 0).getbbox()
        if not box or box == (0, 0, img.width, img.height):
            return data
        out = io.BytesIO()
        img.crop(box).save(out, "PNG")
        return out.getvalue()
    except Exception:
        return data


def trim_share(size: Any) -> tuple[str, float]:
    """Which edges _fit() will trim to get from Seedream's shape to the size asked for, and how much of
    each edge: ("top_bottom", 0.03) for Facebook's 1.91:1 drawn at 16:9. ("", 0) when it fits."""
    from app.core import seedream
    try:
        w, h = (int(x) for x in str(size).lower().split("x"))
        aw, ah = (int(x) for x in seedream.aspect_of(size).split(":"))
    except (TypeError, ValueError):
        return "", 0.0
    if w <= 0 or h <= 0:
        return "", 0.0
    drawn, asked = aw / ah, w / h
    if abs(drawn - asked) / asked < 0.01:
        return "", 0.0
    if drawn < asked:                     # Seedream's is taller: top and bottom go
        return "top_bottom", (1 - drawn / asked) / 2
    return "left_right", (1 - asked / drawn) / 2


def trim_note(size: Any) -> str:
    """Told to Seedream when its picture will be trimmed to fit the platform, so nothing important
    sits where it is cut (Facebook and LinkedIn landscape posts, Facebook covers)."""
    edges, share = trim_share(size)
    if share < 0.01:
        return ""
    pct = max(2, round(share * 100 + 2))  # a little more than is cut, so text isn't touching the edge
    where = "top and bottom" if edges == "top_bottom" else "left and right"
    return (f"\n\nFRAMING: the outer {pct}% at the {where} of this picture will be cut off to fit the platform. "
            f"Keep every word, face, product and logo inside the middle area, clear of those edges.")


# A letterbox: flat white, black or grey bars on two facing edges, each ending in a straight line right
# across the picture. The line is what tells it from a design: a product on a plain white background also
# has plain white edges, but there only the product and the words break the white, not the whole width.
BAND_SHARE = 0.04
BAND_LINE = 0.6


def _bar(a, colour) -> float | None:
    """The brightness of a flat neutral bar along the top of `a` that ends in a line across it, else None."""
    import numpy as np
    h = a.shape[0]
    level = float(a[: max(4, int(h * BAND_SHARE))].mean())
    flat = np.abs(a - level).max(axis=1) < 14            # rows that are all one shade
    end = h if flat.all() else int(flat.argmin())
    if end < max(4, int(h * BAND_SHARE)) or end > h * 0.45:
        return None
    if float(np.abs(colour[:end] - colour[:end].mean(axis=2, keepdims=True)).mean()) > 6:
        return None                                       # a coloured strip is the brand's design
    after = a[min(h - 1, end + 6)]                        # just past the edge's soft pixels
    return level if float((np.abs(after - level) > 14).mean()) >= BAND_LINE else None


def has_bands(picture: bytes) -> bool:
    import numpy as np
    from PIL import Image
    img = Image.open(io.BytesIO(picture)).convert("RGB")
    img.thumbnail((720, 720))
    colour = np.asarray(img, dtype=np.float32)
    a = colour.mean(axis=2)
    for grey, rgb in ((a, colour), (a.T, colour.transpose(1, 0, 2))):
        one, two = _bar(grey, rgb), _bar(grey[::-1], rgb[::-1])
        if one is not None and two is not None and abs(one - two) < 20:
            return True
    return False


# Carousels: slide 1's picture is the look every later slide follows (same person, colours, fonts,
# layout), whichever model made it. Later slides wait for it, up to SLIDE_WAIT seconds (slide 1 can take
# two Seedream tries and then GPT). If slide 1 had to be made by GPT, the later slides go to GPT too, so a
# carousel never mixes the two models' looks, and GPT is given slide 1 as a reference the same way.
# Staging, 18 Dec 2026: slide 1 fell back to GPT, the later slides were made with nothing tying them to it,
# and each slide showed a different woman, layout and background colour.
SLIDE_WAIT = 240
_slides: dict[str, dict] = {}
_slides_lock = threading.Lock()
SLIDE_NOTE = ("\n\nCAROUSEL LOOK: the LAST reference picture is slide 1 of this same carousel. Make this slide "
              "look like part of the same set: the same person or people (same face, hair, skin tone and "
              "clothes), the same colours, background style, fonts and layout. Do NOT copy its words or "
              "its exact scene: use this slide's own words and show what they describe.")


_STYLE = re.compile(r"=== VISUAL STYLE ===(.*?)(?:\n=== |\Z)", re.S)


def style_of(prompt: Any) -> str:
    """The prompt's visual style section ("" when it has none). A brand can pick a different style for
    each slide on purpose; then the slides aren't made to look alike."""
    m = _STYLE.search(prompt if isinstance(prompt, str) else "")
    return " ".join(m.group(1).split()) if m else ""


def _carousel(carousel_id: str) -> dict:
    with _slides_lock:
        now = time.monotonic()
        for k in [k for k, v in _slides.items() if now - v["at"] > 30 * 60]:
            _slides.pop(k, None)
        return _slides.setdefault(carousel_id, {"at": now, "done": threading.Event(), "picture": None,
                                                "engine": "", "style": ""})


def _first_slide_done(carousel_id: str, picture: bytes | None, engine: str, style: str = "") -> None:
    c = _carousel(carousel_id)
    c.update(picture=picture, engine=engine, style=style)
    c["done"].set()


def first_slide_failed() -> None:
    """Slide 1 of the current carousel won't come from the engine (it failed before its picture):
    later slides stop waiting for it."""
    j = _job.get()
    if j.get("carousel_id") and j.get("slide_index") == 0:
        with _slides_lock:
            c = _slides.get(j["carousel_id"])
        if c is not None and not c["done"].is_set():
            _first_slide_done(j["carousel_id"], None, "")


def _is_first_slide() -> bool:
    j = _job.get()
    return bool(j.get("carousel_id")) and j.get("slide_index") == 0


def try_seedream(kwargs: dict, endpoint: str):
    """The picture from Seedream (see _try_seedream). For carousel slide 1 made by Seedream, hands its
    picture to the later slides; when GPT makes slide 1 instead, gpt_made() hands GPT's picture over."""
    j = _job.get()
    made, reason = _try_seedream(kwargs, endpoint)
    if _is_first_slide() and made is not None:
        _first_slide_done(j["carousel_id"], base64.b64decode(made.data[0].b64_json), "seedream",
                          style_of(kwargs.get("prompt")))
    return made, reason


def gpt_made(kwargs: dict, out: Any) -> None:
    """GPT made this picture. For carousel slide 1, its picture becomes the later slides' look. Never raises."""
    if not _is_first_slide():
        return
    picture = None
    try:
        b64 = out.data[0].b64_json
        picture = base64.b64decode(b64) if b64 else None
    except Exception:
        picture = None
    _first_slide_done(_job.get()["carousel_id"], picture, "gpt", style_of(kwargs.get("prompt")))


def gpt_failed() -> None:
    """GPT couldn't make this picture either: if it was slide 1, the later slides stop waiting."""
    first_slide_failed()


def follow_first_slide(kwargs: dict, endpoint: str) -> dict:
    """For a later carousel slide that GPT is about to make: slide 1's picture added as the last reference,
    with the CAROUSEL LOOK note, the same way Seedream gets it. Only the edit endpoint takes pictures, and only
    when the slides share a style. kwargs unchanged otherwise. Blocking (it may wait for slide 1)."""
    j = _job.get()
    if endpoint != "edit" or not j.get("carousel_id") or not (j.get("slide_index") or 0) > 0:
        return kwargs
    with _slides_lock:
        c = _slides.get(j["carousel_id"])
    if c is None:
        return kwargs
    c["done"].wait(SLIDE_WAIT)
    images = _images(kwargs)
    if not c["picture"] or len(images) >= GPT_MAX_REFERENCES or c["style"] != style_of(kwargs.get("prompt")):
        return kwargs
    return {**kwargs, "image": [*images, ("slide-1.png", c["picture"], "image/png")],
            "prompt": kwargs["prompt"] + SLIDE_NOTE}


async def follow_first_slide_async(kwargs: dict, endpoint: str) -> dict:
    import asyncio
    import contextvars
    ctx = contextvars.copy_context()
    return await asyncio.get_running_loop().run_in_executor(None, ctx.run, follow_first_slide, kwargs, endpoint)


# GPT's edit endpoint takes up to 16 pictures.
GPT_MAX_REFERENCES = 16


def _try_seedream(kwargs: dict, endpoint: str):
    """The picture from Seedream, as OpenAI would have returned it, or (None, reason) for GPT to make it.
    Blocking: called where OpenAI's own call would block. Never raises."""
    reason = why_gpt(kwargs)
    if reason:
        gpt_used(endpoint, reason)
        return None, reason
    from app.core import image_capture, seedream
    start = time.monotonic()
    j = _job.get()
    spot = logo_spot(kwargs.get("prompt"))
    prompt = kwargs["prompt"] + trim_note(kwargs.get("size")) + WORDS_NOTE
    spent, tries, busy, banded, touched, faint, again = 0.0, 0, None, 0, None, False, ""
    try:
        logo = _logo(j.get("logo_url")) if spot else None
        if logo is not None:
            prompt += logo_colour_note(logo)
        images = [unpadded(b) for b in (image_capture._bytes_of(i) for i in _images(kwargs)) if b]
        with _slides_lock:
            c = _slides.get(j.get("carousel_id") or "") if (j.get("slide_index") or 0) > 0 else None
        if c is not None:
            c["done"].wait(SLIDE_WAIT)
            if c["engine"] == "gpt":
                record({"engine": "gpt", "endpoint": endpoint, "reason": "carousel_slide1_gpt"})
                return None, "carousel_slide1_gpt"
            if c["picture"] and len(images) < seedream.MAX_REFERENCES and c["style"] == style_of(prompt):
                images.append(c["picture"])
                prompt += SLIDE_NOTE
        while True:
            tries += 1
            out = seedream.generate_sync(prompt + again, images, kwargs.get("size"), timeout=TIMEOUT)
            spent += seedream.expected_cost(len(images)) if out.get("cost") is None else round(out["cost"] * (1 + seedream.FEE), 4)
            picture = _fit(out["image"], kwargs.get("size"), str(kwargs.get("output_format") or "png"))
            if has_bands(picture):
                banded += 1
                print(f"[image-engine] Seedream drew white bands, try {tries} of {LOGO_TRIES}", flush=True)
                if tries >= LOGO_TRIES:
                    _worked()
                    record({"engine": "gpt", "endpoint": endpoint, "reason": "white_bands", "tries": tries,
                            "seedream_cost": round(spent, 4),
                            "seedream_seconds": round(time.monotonic() - start, 1), "references": len(images)})
                    return None, "white_bands"
                continue
            if not spot:
                break
            busy = round(logo_spot_busyness(picture, spot, j.get("platform") or ""), 1)
            touched = round(logo_spot_touched(picture, spot, j.get("platform") or "",
                                              logo.height / logo.width if logo is not None else LOGO_ASPECT), 2)
            if busy <= LOGO_BUSY and touched <= LOGO_TOUCH:
                faint = logo is not None and not logo_shows(picture, logo, spot, j.get("platform") or "")
                if not faint or tries >= LOGO_TRIES:
                    break                # a plain spot in a close colour is still a good picture: keep the last one
                print(f"[image-engine] the logo wouldn't show in the {spot[0]} corner, once more", flush=True)
                again = try_again_note(spot, faint=True)
                continue
            print(f"[image-engine] Seedream put something in the {spot[0]} logo corner (busyness {busy}, touched {touched}), "
                  f"try {tries} of {LOGO_TRIES}", flush=True)
            again = try_again_note(spot)
            if tries >= LOGO_TRIES:
                _worked()  # Seedream answered; this isn't a failure for the pause count
                record({"engine": "gpt", "endpoint": endpoint, "reason": "logo_corner", "tries": tries,
                        "logo_busyness": busy, "logo_touched": touched, "seedream_cost": round(spent, 4),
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
            **({"platform": j["platform"]} if j.get("platform") else {}),
            **({"slide": j["slide_index"] + 1} if j.get("carousel_id") and j.get("slide_index") is not None else {}),
            **({"banded_tries": banded} if banded else {}),
            **({"tries": tries} if tries > 1 else {}), **({"logo_busyness": busy, "logo_touched": touched} if busy is not None else {}),
            **({"logo_faint": True} if faint else {})})
    return _response(picture), ""


async def try_seedream_async(kwargs: dict, endpoint: str):
    """try_seedream() for OpenAI's async client, run in a worker thread so the event loop never waits."""
    import asyncio
    import contextvars
    # Checked here, where the video or edit code's own coroutine is still on the call stack.
    code = _gpt_code(sys._getframe(1))
    if code:
        return None, code
    ctx = contextvars.copy_context()
    return await asyncio.get_running_loop().run_in_executor(None, ctx.run, try_seedream, kwargs, endpoint)


# Reasons that aren't news (no key on this server, video, the Image test page): not worth a log line each.
_QUIET = {"no_key", "video", "edit_image", "image_test"}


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
