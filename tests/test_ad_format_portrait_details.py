"""Portrait + Headline (SEED-102): the logo follows the Brand Playbook's size, the pill's words are centred,
and a tall photo never loses the person's head or puts the headline over the face. No network, no credit."""
import asyncio
import inspect

import pytest
from PIL import Image, ImageDraw

from app.agents.jane_ads import vsg01_orchestrator as v
from app.agents.jane_ads.ad_formats import portrait_headline
from app.agents.jane_ads.ad_formats.legibility import check_legibility
from app.agents.jane_ads.ad_formats.tokens import PLACEHOLDER_TOKENS as T
from app.agents.social_media_manager.services.document_renderer_service import DocumentRendererService as R


def make(size=None, target="urisocial.com", lead="Start at:"):
    return portrait_headline.build_document(
        "https://x.test/p.png", "Never Miss a Customer", "Customer", None, lead, target, tokens=T,
        brand_logo_url="https://x.test/l.png", brand_color="#CD1B78", second_color="#F6C343", logo_size=size)


def _logo(doc):
    return next(l for l in doc["layers"] if l["type"] == "brand_asset")


def test_the_logo_is_the_size_the_playbook_says():
    small, medium, large = (_logo(make(s))["height"] for s in ("small", "medium", "large"))
    assert small < medium < large and _logo(make(None))["height"] == medium
    assert "logo_size=(brand_context or {}).get(\"logo_size\")" in inspect.getsource(v._build_portrait_headline)
    for size in ("small", "medium", "large"):
        doc = make(size)
        logo = _logo(doc)
        pill = [l for l in doc["layers"] if l.get("shape") == "rounded_rect" and l.get("fill_color")][-1]
        above, below = logo["y"] - pill["y"], pill["y"] + pill["height"] - logo["y"] - logo["height"]
        assert above >= 18 and abs(above - below) <= 1
        assert check_legibility(doc, T) == []


@pytest.mark.parametrize("target,lead", [("urisocial.com", "Start at:"), ("@shopgirl", "Message us:"), ("vfarmers.com", None)])
def test_the_pills_words_have_the_same_space_above_and_below(target, lead):
    doc = make("small", target, lead)
    pill = next(l for l in doc["layers"] if l.get("shape") == "rounded_rect" and l.get("fill_color"))
    canvas = Image.new("RGBA", (1080, 1080), "white")
    for l in doc["layers"]:
        if l["type"] == "text" and l["content"] in (target, lead):
            asyncio.run(R._render_text(canvas, l))
    rows = canvas.convert("L").point(lambda p: 255 if p < 128 else 0).getbbox()
    assert abs((rows[1] - pill["y"]) - (pill["y"] + pill["height"] - rows[3])) <= 3


def _photo(w, h, hair, chin):
    """Grey, with the head drawn as a red block from hair to chin (shares of the height)."""
    img = Image.new("RGB", (w, h), (120, 120, 120))
    ImageDraw.Draw(img).rectangle([w * 0.35, h * hair, w * 0.65, h * chin], fill=(255, 0, 0))
    return img


@pytest.mark.parametrize("w,h,top,chin", [(1080, 1920, 0.22, 0.53), (1080, 1350, 0.06, 0.31), (1080, 1920, 0.5, 0.6),
                                          (1080, 1920, 0.1, 0.2)])
def test_a_tall_photo_keeps_the_whole_head_above_the_words(monkeypatch, w, h, top, chin):
    hair = max(0.0, top - 0.45 * (chin - top))
    monkeypatch.setattr(R, "_main_face", staticmethod(lambda photo: (top, chin)))
    out = R._cover_with_head(_photo(w, h, hair, chin), 1080, 1080, (0.55, 0.3), 0.55).convert("RGB")
    assert out.size == (1080, 1080)
    red = [y for y in range(1080) if out.getpixel((540, y))[0] > 200 and out.getpixel((540, y))[1] < 60]
    full = (chin - hair) * h
    assert red and red[-1] <= 0.55 * 1080 + 6
    assert len(red) >= full * 0.64, "the head is whole, at most a little smaller"


def test_no_face_found_keeps_the_top_and_a_square_photo_is_untouched(monkeypatch):
    seen = []
    monkeypatch.setattr(R, "_main_face", staticmethod(lambda photo: seen.append(1)))
    out = R._cover_with_head(_photo(1080, 1920, 0.08, 0.3), 1080, 1080, (0.55, 0.3), 0.55)
    assert out.size == (1080, 1080) and out.getpixel((540, 40))[0] > 200
    square = _photo(1080, 1080, 0.1, 0.4)
    assert R._cover_with_head(square, 1080, 1080, (0.55, 0.3), 0.55).tobytes() == square.tobytes() and len(seen) == 1


def test_the_face_finder_is_there_and_runs(capsys):
    assert R._main_face(Image.new("RGB", (400, 700), (90, 90, 90))) is None
    assert "failed" not in capsys.readouterr().out
