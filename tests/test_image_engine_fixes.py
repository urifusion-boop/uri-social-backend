"""Seedream review fixes (Dec 2026): TikTok logo check, trimmed edges, Edit Image on GPT, white bands,
carousel slides following slide 1, slide wording, the logo, caption dashes. No network, no credit."""
import base64
import io
import os
import re
import threading
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from app.core import image_engine as eng, seedream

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
    if results[0][0] is None:                     # GPT makes slide 1, as the wrapper would
        eng.gpt_made({"prompt": "SLIDE ONE\n=== VISUAL STYLE ===\nBold\n=== FORMAT ===\nx"}, _gpt_out(GPT_SLIDE_ONE))
    t2.join(10)
    return results, seen


GPT_SLIDE_ONE = b"gpt-slide-one"


def _gpt_out(picture: bytes):
    return eng._response(picture)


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


def _later_slide_kwargs(style="Bold"):
    return {"prompt": f"slide two\n=== VISUAL STYLE ===\n{style}\n=== FORMAT ===\nx", "size": "1024x1024",
            "image": [("brand.png", b"brand", "image/png")]}


def test_gpt_slides_follow_gpt_slide_one(monkeypatch):
    # Staging 18 Dec: slide 1 fell back to GPT and every later slide was made with nothing tying it to slide 1.
    monkeypatch.setattr(eng, "_failed", lambda e: "error")
    _run_slides(monkeypatch, first_ok=False)
    eng.set_job("instagram", "car-1", 1)
    sent = eng.follow_first_slide(_later_slide_kwargs(), "edit")
    assert sent["image"][-1][1] == GPT_SLIDE_ONE and len(sent["image"]) == 2
    assert "CAROUSEL LOOK" in sent["prompt"] and sent["prompt"].startswith("slide two")


def test_gpt_slide_follows_seedream_slide_one(monkeypatch):
    # Slide 2 falls back to GPT (e.g. its logo corner): it still gets slide 1 as its look.
    _run_slides(monkeypatch)
    eng.set_job("instagram", "car-1", 2)
    sent = eng.follow_first_slide(_later_slide_kwargs(), "edit")
    assert len(sent["image"]) == 2 and "CAROUSEL LOOK" in sent["prompt"]


def test_gpt_slide_with_its_own_style_or_no_pictures_is_left_alone(monkeypatch):
    _run_slides(monkeypatch)
    eng.set_job("instagram", "car-1", 1)
    own = _later_slide_kwargs("Minimal")
    assert eng.follow_first_slide(own, "edit") is own
    plain = {"prompt": "slide two\n=== VISUAL STYLE ===\nBold\n=== FORMAT ===\nx", "size": "1024x1024"}
    assert eng.follow_first_slide(plain, "generate") is plain    # generate takes no pictures
    eng.set_job("instagram", None, None)
    single = _later_slide_kwargs()
    assert eng.follow_first_slide(single, "edit") is single     # not a carousel


def test_slide_one_failing_on_gpt_too_lets_the_others_go(monkeypatch):
    monkeypatch.setattr(eng, "SLIDE_WAIT", 30)
    with eng._slides_lock:
        eng._slides.clear()
    eng.set_job("instagram", "car-3", 0)
    eng.gpt_failed()
    eng.set_job("instagram", "car-3", 1)
    import time
    t = time.monotonic()
    k = _later_slide_kwargs()
    assert eng.follow_first_slide(k, "edit") is k and time.monotonic() - t < 2


def test_wrapper_reports_gpt_slide_one_and_feeds_later_slides(monkeypatch):
    from app.core import ai_models
    monkeypatch.setattr(eng, "why_gpt", lambda kw: "no_key")
    monkeypatch.setattr(eng, "record", lambda row: None)
    with eng._slides_lock:
        eng._slides.clear()
    sent = []

    def edit(self, **kw):
        sent.append(kw)
        return _gpt_out(b"slide-%d" % len(sent))
    wrapped = ai_models._wrap(edit, lambda kw: kw, "edit")
    eng.set_job("instagram", "car-4", 0)
    wrapped(None, **{**_later_slide_kwargs(), "prompt": "one\n=== VISUAL STYLE ===\nBold\n=== FORMAT ===\nx"})
    eng.set_job("instagram", "car-4", 1)
    wrapped(None, **_later_slide_kwargs())
    assert len(sent[0]["image"]) == 1
    assert sent[1]["image"][-1][1] == b"slide-1" and "CAROUSEL LOOK" in sent[1]["prompt"]


# Style-guide ("make one like this") carousels: one set, in the brand's colours
def test_style_guide_slides_of_one_carousel_share_one_layout_choice():
    from app.agents.social_media_manager.services.custom_visual_guide_v2_service import CustomVisualGuideV2Service as V
    picks = {V.variation_for("carousel-abc") for _ in range(20)}
    assert len(picks) == 1


def test_style_guide_colours_are_the_brands_never_the_references():
    from app.agents.social_media_manager.services.custom_visual_guide_v2_service import CustomVisualGuideV2Service as V
    rule = V.colour_rule("URI", ["#ffffff", "#c61e77", "#000000"], {"dominant_color": "#1E4FBF"}, "single_bright_accent",
                         "a bold, dominant colored background fills most of the frame")
    assert "#c61e77" in rule and "#1E4FBF" in rule and "must not appear" in rule
    assert "Every colour you add" in rule
    assert V.colour_rule("URI", [], {}, "", "") == "match reference palette"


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


# 6. Nothing is ever drawn behind the logo; the picture suits the logo instead
def _S():
    from app.agents.social_media_manager.services.image_content_service import ImageContentService
    return ImageContentService


def _paste(monkeypatch, logo, colour):
    import requests
    monkeypatch.setattr(requests, "get", lambda *a, **k: type("R", (), {
        "content": png(logo), "raise_for_status": lambda self: None})())
    base = base64.b64encode(png(Image.new("RGB", (1000, 1000), colour))).decode()
    out, box = _S()._overlay_logo(base, "http://x/logo.png", "top_right", "large", return_geometry=True)
    return Image.open(io.BytesIO(base64.b64decode(out))).convert("RGB"), box


def _far(px, colour):
    return max(abs(a - b) for a, b in zip(px, colour)) > 25


@pytest.mark.parametrize("card", [(0, 0, 0, 0), (255, 255, 255, 255)])          # see-through, or saved on white
@pytest.mark.parametrize("colour", [(236, 64, 122), (120, 70, 40), (20, 20, 20)])
def test_no_box_or_patch_behind_the_logo(monkeypatch, card, colour):
    logo = Image.new("RGBA", (300, 200), card)
    ImageDraw.Draw(logo).rectangle([40, 40, 260, 160], outline=(200, 20, 100, 255), width=14)
    img, b = _paste(monkeypatch, logo, colour)
    cx, cy = b["x"] + b["width"] // 2, b["y"] + b["height"] // 2
    assert not _far(img.getpixel((cx, cy)), colour), "the hole in the logo shows the picture"
    for x, y in ((b["x"] - 6, cy), (b["x"] + b["width"] + 6, cy), (cx, b["y"] - 6), (cx, b["y"] + b["height"] + 6)):
        assert not _far(img.getpixel((x, y)), colour)


def test_a_badge_keeps_its_white_letters_and_a_coloured_card_stays():
    badge = Image.new("RGBA", (300, 200), (255, 255, 255, 255))
    d = ImageDraw.Draw(badge)
    d.ellipse([20, 10, 280, 190], fill=(200, 20, 100, 255))
    d.rectangle([110, 80, 190, 120], fill=(255, 255, 255, 255))
    out = _S().without_white_card(badge)
    assert out.getpixel((150, 100)) == (255, 255, 255, 255) and out.getpixel((2, 2))[3] == 0
    card = Image.new("RGBA", (300, 200), (200, 20, 100, 255))
    assert _S().without_white_card(card) is card
    blank = Image.new("RGBA", (300, 200), (255, 255, 255, 255))
    assert _S().without_white_card(blank) is blank


def test_a_small_sign_under_the_logo_counts_as_something_there():
    img = Image.new("RGB", (1728, 912), (150, 100, 70))
    assert eng.logo_spot_touched(png(img), ("bottom_right", 0.08)) < 0.05
    d = ImageDraw.Draw(img)
    for k in range(6):
        d.text((1570, 760 + k * 12), "Good design fits", fill=(20, 20, 20))
    assert eng.logo_spot_touched(png(img), ("bottom_right", 0.08)) > eng.LOGO_TOUCH


def _made(monkeypatch, pictures, logo):
    asked = []

    def fake(prompt, images, size, timeout=0):
        asked.append(prompt)
        return {"image": png(pictures[len(asked) - 1]), "cost": 0.02}
    rows = []
    monkeypatch.setattr(seedream, "key_now", lambda: "k")
    monkeypatch.setattr(seedream, "generate_sync", fake)
    monkeypatch.setattr(eng, "record", rows.append)
    monkeypatch.setattr(eng, "_logo", lambda url: logo)
    prompt = "A post" + _S().build_logo_space_note({"logo_url": "x", "logo_position": "top_left", "logo_size": "large"})
    with eng.job("instagram", logo_url="http://x/logo.png"):
        made, why = eng._try_seedream({"prompt": prompt, "size": "1024x1024"}, "generate")
    return made, asked, rows


def test_a_logo_that_would_not_show_gets_a_new_picture_not_a_patch(monkeypatch):
    logo = Image.new("RGBA", (120, 60), (0, 0, 0, 0))
    ImageDraw.Draw(logo).rounded_rectangle([0, 0, 119, 59], 24, fill=(233, 30, 99, 255))
    pink, cream = (Image.new("RGB", (1024, 1024), c) for c in ((236, 64, 122), (250, 244, 235)))
    made, asked, rows = _made(monkeypatch, [pink, cream], logo)
    assert made is not None and len(asked) == 2 and "logo_faint" not in rows[-1]
    assert "#E91E63" in asked[0] and "naturally light" in asked[0]
    assert "Never make up a business" in asked[0]
    assert "turned down" not in asked[0] and "top left corner: the background there was too close" in asked[1]
    made, asked, rows = _made(monkeypatch, [pink, pink], logo)
    assert made is not None and len(asked) == 2 and rows[-1]["logo_faint"]       # kept, never patched
    made, asked, rows = _made(monkeypatch, [pink], None)                          # logo unreadable: as before
    assert made is not None and "LOGO COLOUR" not in asked[0]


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


def test_a_logo_half_on_its_own_colour_counts_as_lost():
    logo = Image.new("RGBA", (120, 60), (0, 0, 0, 0))
    ImageDraw.Draw(logo).rounded_rectangle([0, 0, 119, 59], 24, fill=(233, 30, 99, 255))
    half = Image.new("RGB", (400, 400), (255, 255, 255))
    half.paste((236, 64, 122), (200, 0, 400, 400))
    assert _S().logo_contrast(half, logo, 140, 20) < _S().LOGO_MIN_CONTRAST < _S().logo_contrast(half, logo, 20, 20)


@pytest.mark.parametrize("before,after", [
    ("Open 9am–5pm, Monday–Friday", "Open 9am to 5pm, Monday to Friday"),
    ("Jan – Mar", "Jan to Mar"), ("Really fast. — Uri", "Really fast. Uri"),
    ("See https://uri.com/a–b — today", "See https://uri.com/a–b, today"),
    ("Save 10%–20%", "Save 10% to 20%"), ("Lagos — Abuja", "Lagos, Abuja")])
def test_ranges_links_and_sign_offs_keep_their_meaning(before, after):
    from app.agents.social_media_manager.services.caption_validator_service import CaptionValidatorService as C
    assert C.without_dashes(before) == after
