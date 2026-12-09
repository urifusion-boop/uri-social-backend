"""The customer's real product is pasted into generated images instead of redrawn.

Prod, 7 Dec 2026: a Date & Tamarind Drink bottle came back with a plain white label,
no logo or website, and 5458 written as 5453 — the AI had redrawn it from a misread
description of the label. The upload was a screenshot of several products.
"""
import base64
import io
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image, ImageDraw

from app.agents.social_media_manager.services import product_compositing_service as pcs
from app.agents.social_media_manager.services.image_content_service import ImageContentService


def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _bottle(w=120, h=300, colour=(200, 30, 30, 255)) -> Image.Image:
    img = Image.new("RGBA", (w, h), colour)
    ImageDraw.Draw(img).rectangle([20, 120, w - 20, 220], fill=(255, 255, 255, 255))  # label
    return img


def _cutout(*items, size=(800, 900), ghost=False) -> bytes:
    canvas = Image.new("RGBA", size, (0, 0, 0, 0))
    for img, pos in items:
        canvas.alpha_composite(img, pos)
    if ghost:  # faint leftover the cut-out model half-removed
        canvas.alpha_composite(Image.new("RGBA", (200, 200), (120, 200, 120, 60)), (550, 650))
    return _png(canvas)


def test_single_product_photo_is_one_trimmed_product():
    products = pcs.isolate_products(_cutout((_bottle(), (300, 200))))
    assert len(products) == 1
    assert products[0].size == (120, 300)  # transparent margins trimmed away


def test_collage_is_split_into_separate_products_largest_first():
    products = pcs.isolate_products(_cutout(
        (_bottle(120, 300), (60, 60)),
        (_bottle(260, 340, (230, 140, 20, 255)), (420, 40)),
        (_bottle(150, 260, (90, 50, 20, 255)), (300, 560)),
    ))
    assert [p.size for p in products] == [(260, 340), (150, 260), (120, 300)]


def test_faint_ghosts_and_specks_are_not_products():
    speck = Image.new("RGBA", (6, 6), (0, 0, 0, 255))
    products = pcs.isolate_products(_cutout((_bottle(), (100, 100)), (speck, (700, 50)), ghost=True))
    assert len(products) == 1 and products[0].size == (120, 300)


def test_small_pieces_beside_a_product_stay_with_it():
    date = Image.new("RGBA", (30, 18), (90, 40, 20, 255))
    products = pcs.isolate_products(_cutout((_bottle(), (300, 200)), (date, (425, 480))))
    assert len(products) == 1
    assert products[0].size == (155, 300)  # bottle plus the date lying next to it


def test_real_product_goes_right_and_is_never_blown_up():
    x, y, w, h = pcs.real_product_rect(1080, 1350, (183, 516))
    assert (w, h) == (int(183 * pcs.MAX_UPSCALE), int(516 * pcs.MAX_UPSCALE))  # small photo: capped, stays sharp
    assert x >= 1080 * 0.56 and y + h == int(1350 * 0.86)
    x, y, w, h = pcs.real_product_rect(1080, 1350, (1200, 3000))
    assert h == int(1350 * 0.86) - int(1350 * 0.20) and x + w <= 1080 * 0.94  # big photo: shrunk into the column


def test_fit_placement_keeps_shape_and_stands_on_the_box_bottom():
    x, y, w, h = pcs.fit_placement((100, 100, 400, 600), (120, 300))
    assert (w, h) == (240, 600)
    assert y + h == 700 and x == 100 + (400 - 240) // 2


def test_paste_puts_the_real_pixels_in_the_rect():
    scene = _png(Image.new("RGBA", (1000, 1000), (10, 120, 200, 255)))
    out = Image.open(io.BytesIO(pcs.paste_product(scene, _bottle(), (400, 300, 120, 300)))).convert("RGB")
    assert out.getpixel((460, 310)) == (200, 30, 30)   # bottle body
    assert out.getpixel((460, 470)) == (255, 255, 255)  # its label
    assert out.getpixel((50, 50)) == (10, 120, 200)     # scene untouched


@pytest.mark.asyncio
async def test_one_product_needs_no_ai_pick():
    with patch("app.services.AIService.AIService.chat_completion", new=AsyncMock()) as ai:
        assert await pcs.pick_product([_bottle()], "Date drink") == 0
    ai.assert_not_called()


class _Resp:
    def __init__(self, text):
        msg = type("M", (), {"content": text})
        self.choices = [type("C", (), {"message": msg})]


@pytest.mark.asyncio
@pytest.mark.parametrize("reply,expected", [
    ('{"pick": 2, "reason": "the tamarind drink"}', 1),
    ('{"pick": 0, "reason": "all cut badly"}', None),
    ('{"pick": 9}', None),
    ("not json", None),
])
async def test_ai_pick_from_a_collage(reply, expected):
    with patch("app.services.AIService.AIService.chat_completion", new=AsyncMock(return_value=_Resp(reply))):
        assert await pcs.pick_product([_bottle(), _bottle(), _bottle()], "Tamarind Drink") == expected


def _scene_data_url(size):
    buf = io.BytesIO()
    Image.new("RGB", size, (10, 120, 200)).save(buf, format="WEBP")
    return "data:image/webp;base64," + base64.b64encode(buf.getvalue()).decode()


async def _generate(composite, cutout_bytes, pick=0):
    calls = {}

    async def fake_dalle(prompt, size, reference_image=None, reference_images=None):
        calls["prompt"], calls["reference_image"] = prompt, reference_image
        w, h = map(int, size.split("x"))
        return {"success": True, "url": _scene_data_url((w, h))}

    cutout_url = "data:image/png;base64," + base64.b64encode(cutout_bytes).decode()
    with patch("app.utils.background_removal.remove_background", new=AsyncMock(return_value=cutout_url)), \
         patch("app.agents.social_media_manager.services.product_references.load_image", new=AsyncMock(return_value=None)), \
         patch.object(ImageContentService, "_call_dalle_api", new=fake_dalle), \
         patch.object(pcs, "pick_product", new=AsyncMock(return_value=pick)), \
         patch("app.agents.social_media_manager.services.product_analysis_service.ProductAnalysisService.analyze_product_forensically",
               new=AsyncMock(return_value={})) as forensic:
        result = await ImageContentService._generate_platform_image(
            platform="instagram", content="Date & Tamarind Drink", seed_content="Promote our Date & Tamarind Drink",
            brand_context={"brand_name": "Macariusville"}, reference_image="https://example.com/upload.png",
            composite_real_product=composite,
        )
    return result, calls, forensic


@pytest.mark.asyncio
async def test_real_product_is_pasted_not_redrawn():
    result, calls, forensic = await _generate(True, _cutout((_bottle(), (300, 200))))
    assert result["status"], result
    assert calls["reference_image"] is None  # the AI never sees the product to redraw it
    assert "TEXT ON THE LEFT, THE REAL PRODUCT ON THE RIGHT" in calls["prompt"]
    forensic.assert_not_called()  # no label reading needed
    img = Image.open(io.BytesIO(base64.b64decode(result["responseData"]["image_url"].split(",", 1)[1]))).convert("RGB")
    reds = sum(1 for px in img.getdata() if px[0] > 170 and px[1] < 70 and px[2] < 70)
    assert reds > 5000  # the real bottle's pixels are in the image


@pytest.mark.asyncio
async def test_no_clean_product_falls_back_to_the_redraw():
    result, calls, forensic = await _generate(True, _cutout((_bottle(), (300, 200))), pick=None)
    assert result["status"]
    assert calls["reference_image"] is not None
    assert "THE REAL PRODUCT ON THE RIGHT" not in calls["prompt"]
    forensic.assert_called_once()


@pytest.mark.asyncio
async def test_product_too_small_to_paste_is_redrawn_alone_not_the_whole_collage():
    collage = _cutout((_bottle(100, 250), (60, 60)), (_bottle(300, 400, (230, 140, 20, 255)), (420, 40)))
    result, calls, forensic = await _generate(True, collage, pick=1)  # picks the 100x250 bottle
    assert result["status"]
    assert "THE REAL PRODUCT ON THE RIGHT" not in calls["prompt"]
    sent = Image.open(io.BytesIO(base64.b64decode(calls["reference_image"].split(",", 1)[1])))
    assert sent.size == (100, 250)  # only the picked product goes to the redraw
    forensic.assert_called_once()


@pytest.mark.asyncio
async def test_switched_off_keeps_the_redraw():
    result, calls, forensic = await _generate(False, _cutout((_bottle(), (300, 200))))
    assert calls["reference_image"] is not None
    forensic.assert_called_once()


def test_requested_by_default_but_gated_off_by_env():
    """Requests still ask for it, but nothing is pasted unless PRODUCT_REAL_COMPOSITING=1."""
    import inspect
    from app.agents.social_media_manager.routers import complete_social_manager as csm
    assert csm.ContentGenerationRequest.model_fields["use_true_compositing"].default is True
    assert 'os.getenv("PRODUCT_REAL_COMPOSITING", "0") == "1"' in inspect.getsource(csm)
