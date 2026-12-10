"""
A brand with its own style guide got none of the product label steps: the whole grid upload went
in as one picture and the label text was whatever the model drew (found on prod, 10 Dec 2026).
"""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

from app.agents.social_media_manager.services import label_restore, product_references as pr
from app.agents.social_media_manager.services.custom_visual_guide_v2_service import CustomVisualGuideV2Service
from app.agents.social_media_manager.services.image_content_service import ImageContentService
from app.agents.social_media_manager.services.product_analysis_service import ProductAnalysisService
from tests.test_custom_visual_guide_v2_logo_placement import _fake_db
from tests.test_product_references import _product

LABELLED = {"product_type": "bottle", "label": {"present": True, "text_lines": ["Date & Tamarind", "+234 706 648 5458"]}}
BARE = {"product_type": "person", "label": {"present": False, "text_lines": []}}
CUTOUT = "data:image/png;base64,QUE="


def _generate(picked, spec, medium="photographic", products_error=None, brand=None):
    calls = {}
    put_back = AsyncMock(side_effect=lambda resp, products: {**resp, "url": "data:image/png;base64,UkVBTA=="})

    async def fake_dalle(**kw):
        calls.update(kw)
        return {"success": True, "url": "data:image/png;base64,ZmFrZQ=="}

    async def run():
        db = _fake_db()
        db["x"].find_one.return_value["style_profile"] = {"medium": medium}
        with patch.object(ImageContentService, "_call_dalle_api", side_effect=fake_dalle), \
             patch.object(ImageContentService, "_put_back_labels", new=put_back), \
             patch.object(label_restore, "label_box", return_value=(0.1, 0.1, 0.9, 0.9)), \
             patch.object(pr, "products_for_post", new=AsyncMock(return_value=picked, side_effect=products_error)) as split, \
             patch.object(ProductAnalysisService, "analyze_product_forensically", new=AsyncMock(return_value=spec)):
            out = await CustomVisualGuideV2Service.generate_image_with_v2_guide(
                guide_id="507f1f77bcf86cd799439011", brand_context=brand or {"brand_name": "Macariusville"},
                seed_content="Our drinks", headline="h", subtext="", cta="Order now", platform="instagram", db=db,
                override_reference_image=CUTOUT, product_upload="https://example.com/upload.png",
                post_text="Try the Tamarind Drink")
            return out, split
    out, split = asyncio.run(run())
    return out, calls, put_back, split


def _grid(*names):
    return [{"image": _product(258, 607, (120, 70, 40), i), "name": n} for i, n in enumerate(names)]


def test_a_grid_is_split_from_the_original_upload_and_each_product_sent_with_its_label():
    out, calls, put_back, split = _generate(_grid("Tamarind Drink", "Date Biscuit"), LABELLED)
    split.assert_awaited_once_with("https://example.com/upload.png", "Try the Tamarind Drink", "Our drinks")
    assert len(calls["reference_images"]) == 2 and "reference_image" not in calls
    assert "PRODUCT 1 OF 2: Tamarind Drink" in calls["prompt"] and "+234 706 648 5458" in calls["prompt"]
    assert [p["name"] for p in put_back.await_args.args[1]] == ["Tamarind Drink", "Date Biscuit"]
    assert out["image_url"].endswith("UkVBTA==")  # the image with the real labels on it


def test_the_logo_corner_is_named_again_after_the_product_details():
    """On staging the headline ran into the logo once the product details made the prompt long."""
    brand = {"brand_name": "M", "logo_url": "https://example.com/l.png", "logo_position": "top_left", "logo_size": "large"}
    with patch.object(ImageContentService, "_overlay_logo", return_value=("ZmFrZQ==", {"x": 1, "y": 1, "width": 2, "height": 2})), \
         patch("app.utils.s3_upload.upload_bytes", new=AsyncMock(return_value="https://cdn.example/f.png")):
        _, calls, _, _ = _generate(_grid("Tamarind Drink"), LABELLED, brand=brand)
    assert calls["prompt"].strip().startswith("🚨 CRITICAL - KEEP THE TOP-LEFT")
    last = calls["prompt"].split("=== ")[-1]
    assert last.startswith("FINAL LAYOUT CHECK") and "top-left" in last and "22%" in last
    _, calls, _, _ = _generate(_grid("Tamarind Drink"), LABELLED)
    assert "FINAL LAYOUT CHECK" not in calls["prompt"]  # no logo


def test_one_product_from_a_grid_is_sent_alone_not_the_whole_grid():
    _, calls, put_back, _ = _generate(_grid("Tamarind Drink"), LABELLED)
    assert calls["reference_image"] != CUTOUT and calls["reference_image"].startswith("data:image")
    put_back.assert_awaited_once()


def test_a_plain_product_photo_keeps_its_label():
    _, calls, put_back, _ = _generate([{"image": _product(600, 800, (9, 9, 9), 1), "name": ""}], LABELLED)
    assert calls["reference_image"] == CUTOUT
    assert "+234 706 648 5458" in calls["prompt"] and "stays a real, photographed object" in calls["prompt"]
    put_back.assert_awaited_once()


@pytest.mark.parametrize("medium", ["illustrated", "hand_drawn", "flat_graphic"])
def test_a_drawn_look_keeps_the_words_but_gets_no_photographed_label(medium):
    _, calls, put_back, _ = _generate(_grid("Tamarind Drink"), LABELLED, medium=medium)
    assert "+234 706 648 5458" in calls["prompt"]
    assert "PHOTOGRAPH of a real object" not in calls["prompt"]  # would fight the guide's look
    assert f"genuine {medium} rendering" in calls["prompt"]
    put_back.assert_not_awaited()


@pytest.mark.parametrize("picked,spec,err", [
    ([{"image": Image.new("RGB", (60, 80)), "name": ""}], BARE, None),   # a person, a place
    ([], LABELLED, RuntimeError("vision down")),                         # the steps failed
])
def test_any_other_upload_is_restyled_as_before(picked, spec, err):
    out, calls, put_back, _ = _generate(picked, spec, products_error=err)
    assert out["success"] and calls["reference_image"] == CUTOUT
    assert "Apply this visual style to the uploaded image's actual subject" in calls["prompt"]
    assert "PRODUCT" not in calls["prompt"]
    put_back.assert_not_awaited()
