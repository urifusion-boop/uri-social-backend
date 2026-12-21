"""Seedream review fixes (Dec 2026): TikTok logo check, trimmed edges, Edit Image on GPT, white bands,
carousel slides following slide 1, slide wording, logo plate, caption dashes. No network, no credit."""
import base64
import io
import os
import re
import threading
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from app.core import image_engine as eng

ROOT = Path(__file__).resolve().parents[1]


def png(img):
    b = io.BytesIO()
    img.save(b, "PNG")
    return b.getvalue()


def scene(w=540, h=960, top_text_at=None):
    img = Image.new("RGB", (w, h), (240, 150, 180))
    d = ImageDraw.Draw(img)
    for i in range(0, w, 20):
        d.line([(i, h // 3), (w - i, 2 * h // 3)], fill=(30, 30, 30), width=3)
    if top_text_at is not None:
        for k in range(8):
            d.rectangle([w - 120 + k * 12, top_text_at, w - 115 + k * 12, top_text_at + 40], fill=(0, 0, 0))
    return img


# 1. TikTok logo check looks where the logo really goes (14% down)
def test_tiktok_logo_check_looks_below_the_search_bar():
    spot = ("top_right", 0.08)
    pic = png(scene(top_text_at=int(960 * 0.15)))
    assert eng.logo_spot_busyness(pic, spot) < eng.LOGO_BUSY           # the very top is plain
    assert eng.logo_spot_busyness(pic, spot, "tiktok") > eng.LOGO_BUSY  # TikTok's logo spot is not


# 2. Trimmed edges: Seedream is told when its picture loses its edges
def test_trim_note_for_facebook_landscape_only():
    assert eng.trim_share("1728x912")[0] == "top_bottom"
    assert 0.02 < eng.trim_share("1728x912")[1] < 0.04
    assert "top and bottom" in eng.trim_note("1728x912")
    for size in ("1024x1024", "1120x1408", "944x1680", "1680x944"):
        assert eng.trim_note(size) == ""


# 3/4. Edit Image and video stay on GPT, and every file that makes those pictures is covered
def test_edit_image_code_goes_to_gpt():
    ns = {"eng": eng}
    code = compile("def call():\n    return eng.why_gpt({'prompt': 'x'})\n",
                   str(ROOT / "app/agents/social_media_manager/services/image_editing_service.py"), "exec")
    exec(code, ns)
    assert ns["call"]() == "edit_image"


def test_every_video_and_edit_picture_file_is_kept_on_gpt():
    calls = re.compile(r"images\.(edit|generate)\(")
    missed = []
    for p in (ROOT / "app").rglob("*.py"):
        rel = str(p.relative_to(ROOT))
        if not calls.search(p.read_text(errors="ignore")):
            continue
        if ("video" in rel or "edit" in Path(rel).name) and not (eng._VIDEO_CODE.search(rel) or eng._EDIT_CODE.search(rel)):
            missed.append(rel)
    assert not missed, f"make these GPT-only in image_engine.py: {missed}"


# 5. White bands
def test_see_through_padding_is_removed_from_references():
    ref = Image.new("RGBA", (400, 800), (0, 0, 0, 0))
    ref.paste(Image.new("RGBA", (400, 300), (200, 40, 40, 255)), (0, 250))
    out = Image.open(io.BytesIO(eng.unpadded(png(ref))))
    assert out.size == (400, 300)
    solid = png(Image.new("RGB", (100, 100), (1, 2, 3)))
    assert eng.unpadded(solid) == solid


def test_letterboxed_picture_is_caught_and_a_plain_poster_is_not():
    pic = scene()
    boxed = Image.new("RGB", (540, 960), (255, 255, 255))
    boxed.paste(pic.resize((540, 600)), (0, 180))
    assert eng.has_bands(png(boxed))
    assert not eng.has_bands(png(pic))
    plain_top = scene()
    ImageDraw.Draw(plain_top).rectangle([0, 0, 540, 200], fill=(255, 255, 255))
    assert not eng.has_bands(png(plain_top))     # one plain edge is a design, not a letterbox


# 8. Carousel: later slides use slide 1 as their look; slide 1 on GPT keeps the rest on GPT
def _run_slides(monkeypatch, first_ok=True, style2="Bold"):
    seen = {}
    monkeypatch.setattr(eng, "why_gpt", lambda kw: "")
    monkeypatch.setattr(eng, "record", lambda row: None)
    first = png(scene())

    def gen(prompt, images, size, timeout):
        if "SLIDE ONE" in prompt and not first_ok:
            raise RuntimeError("boom")
        seen.setdefault("calls", []).append((prompt, len(images)))
        return {"image": first, "cost": 0.02}
    from app.core import seedream
    monkeypatch.setattr(seedream, "generate_sync", gen)
    results = {}

    def slide(i, text, style):
        if i:
            eng.set_job("instagram", "car-1", i)
        results[i] = eng.try_seedream({"prompt": f"{text}\n=== VISUAL STYLE ===\n{style}\n=== FORMAT ===\nx",
                                       "size": "1024x1024"}, "generate")
    with eng._slides_lock:
        eng._slides.clear()
    eng.set_job("instagram", "car-1", 0)          # slide 1's task starts first
    t2 = threading.Thread(target=lambda: slide(1, "slide two", style2))
    t2.start()
    slide(0, "SLIDE ONE", "Bold")
    t2.join(10)
    return results, seen


def test_later_slides_follow_slide_one(monkeypatch):
    results, seen = _run_slides(monkeypatch)
    assert results[1][0] is not None
    two = [c for c in seen["calls"] if "slide two" in c[0]][0]
    assert two[1] == 1 and "CAROUSEL LOOK" in two[0]


def test_slides_with_their_own_style_are_not_forced_alike(monkeypatch):
    results, seen = _run_slides(monkeypatch, style2="Minimal")
    two = [c for c in seen["calls"] if "slide two" in c[0]][0]
    assert two[1] == 0 and "CAROUSEL LOOK" not in two[0]


def test_slide_one_on_gpt_keeps_the_carousel_on_gpt(monkeypatch):
    monkeypatch.setattr(eng, "_failed", lambda e: "error")
    results, _ = _run_slides(monkeypatch, first_ok=False)
    assert results[0][0] is None and results[1] == (None, "carousel_slide1_gpt")


def test_one_slide_regenerated_alone_does_not_wait(monkeypatch):
    monkeypatch.setattr(eng, "SLIDE_WAIT", 30)
    with eng._slides_lock:
        eng._slides.clear()
    eng.set_job("instagram", "car-2", 2)
    import time
    t = time.monotonic()
    monkeypatch.setattr(eng, "why_gpt", lambda kw: "")
    monkeypatch.setattr(eng, "record", lambda row: None)
    from app.core import seedream
    monkeypatch.setattr(seedream, "generate_sync", lambda *a, **k: {"image": png(scene()), "cost": 0.02})
    made, _ = eng.try_seedream({"prompt": "x", "size": "1024x1024"}, "generate")
    assert made is not None and time.monotonic() - t < 5


# 7. Slide wording
def test_slide_prompt_never_says_this_slide_or_doubles_punctuation():
    from app.agents.social_media_manager.services.slide_prompt import slide_seed, slide_text
    out = slide_seed("Simplify your workflow with URI.", {"headline": "Keep Enquiries Moving",
                                                          "body": "Replies — in one flow.."})
    assert "This slide:" not in out and ".." not in out and "—" not in out
    assert '"Keep Enquiries Moving"' in out and "Do NOT write this text" in out
    assert slide_text({"headline": "A", "body": "B"}) == "A B"


# 6. Logo plate only when the logo disappears
def test_logo_plate_only_when_the_logo_blends_in():
    from app.agents.social_media_manager.services.image_content_service import ImageContentService as S
    logo = Image.new("RGBA", (80, 40), (0, 0, 0, 0))
    ImageDraw.Draw(logo).rectangle([5, 5, 75, 35], outline=(233, 30, 99, 255), width=6)
    pink = Image.new("RGBA", (400, 400), (236, 64, 122, 255))
    white = Image.new("RGBA", (400, 400), (255, 255, 255, 255))
    assert S.logo_plate_if_needed(white, logo, 300, 20) is white
    plated = S.logo_plate_if_needed(pink, logo, 300, 20)
    assert plated is not pink and plated.getpixel((300 - 2, 20 - 2))[:3] != (236, 64, 122)


# 9. Captions
def test_captions_lose_their_dashes():
    from app.agents.social_media_manager.services.caption_validator_service import CaptionValidatorService as C
    assert C.without_dashes("a conversation—or cost you a sale") == "a conversation, or cost you a sale"
    assert C.without_dashes("Mon–Fri 9–5, ₦5,000 – ₦8,000") == "Mon to Fri 9 to 5, ₦5,000 to ₦8,000"
    assert C.without_dashes("a 2-day follow-up") == "a 2-day follow-up"


# Second check (21 Dec 2026): harder cases for the bands, the logo and the captions
def _boxed(colour, side=False):
    noise = Image.effect_noise((540, 540), 90).convert("RGB")
    img = Image.new("RGB", (900, 540) if side else (540, 900), colour)
    img.paste(noise, (180, 0) if side else (0, 180))
    return png(img)


@pytest.mark.parametrize("colour", [(255, 255, 255), (0, 0, 0), (225, 225, 225)])
def test_bars_of_any_neutral_shade_are_caught(colour):
    assert eng.has_bands(_boxed(colour)) and eng.has_bands(_boxed(colour, side=True))


@pytest.mark.parametrize("background", [(255, 255, 255), (248, 246, 243)])
def test_a_product_on_a_plain_white_background_is_a_design(background):
    img = Image.new("RGB", (1080, 1350), background)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([300, 430, 780, 980], 40, fill=(190, 40, 80))
    d.rectangle([80, 1100, 600, 1160], fill=(20, 20, 20))
    assert not eng.has_bands(png(img))


def test_the_brands_own_coloured_strips_are_a_design():
    assert not eng.has_bands(_boxed((190, 30, 80)))


def test_a_logo_half_on_its_own_colour_gets_a_plate_and_a_badge_on_white_does_not():
    from app.agents.social_media_manager.services.image_content_service import ImageContentService as S
    logo = Image.new("RGBA", (120, 60), (0, 0, 0, 0))
    ImageDraw.Draw(logo).rounded_rectangle([0, 0, 119, 59], 24, fill=(233, 30, 99, 255))
    half = Image.new("RGBA", (400, 400), (255, 255, 255, 255))
    half.paste((236, 64, 122, 255), (200, 0, 400, 400))
    assert S.logo_plate_if_needed(half, logo, 140, 20) is not half
    ImageDraw.Draw(logo).rectangle([20, 20, 100, 40], fill=(255, 255, 255, 255))      # white letters in the badge
    white = Image.new("RGBA", (400, 400), (255, 255, 255, 255))
    assert S.logo_plate_if_needed(white, logo, 20, 20) is white


@pytest.mark.parametrize("before,after", [
    ("Open 9am–5pm, Monday–Friday", "Open 9am to 5pm, Monday to Friday"),
    ("Jan – Mar", "Jan to Mar"), ("Really fast. — Uri", "Really fast. Uri"),
    ("See https://uri.com/a–b — today", "See https://uri.com/a–b, today"),
    ("Save 10%–20%", "Save 10% to 20%"), ("Lagos — Abuja", "Lagos, Abuja")])
def test_ranges_links_and_sign_offs_keep_their_meaning(before, after):
    from app.agents.social_media_manager.services.caption_validator_service import CaptionValidatorService as C
    assert C.without_dashes(before) == after


def test_a_logo_with_its_own_background_never_gets_a_frame():
    from app.agents.social_media_manager.services.image_content_service import ImageContentService as S
    logo = Image.new("RGBA", (120, 80), (255, 255, 255, 255))
    ImageDraw.Draw(logo).rectangle([20, 20, 100, 60], outline=(200, 20, 100, 255), width=6)
    white = Image.new("RGBA", (400, 400), (255, 255, 255, 255))
    assert S.logo_plate_if_needed(white, logo, 20, 20) is white
