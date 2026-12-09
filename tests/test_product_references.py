"""Grid uploads are split into their products, and each product the post names gets its own
reference and its own label reading (Macariusville carousel, 7 Dec 2026)."""
import asyncio
import base64
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import numpy as np
from PIL import Image, ImageDraw

from app.agents.social_media_manager.services import product_references as pr
from app.agents.social_media_manager.services.product_analysis_service import ProductAnalysisService


def _product(w, h, colour, seed):
    """A noisy picture standing in for a product photo (real photos vary row to row)."""
    rng = np.random.default_rng(seed)
    arr = np.clip(np.array(colour) + rng.normal(0, 30, (h, w, 3)), 0, 255).astype("uint8")
    return Image.fromarray(arr, "RGB")


def _grid(rows=2, cols=2, cell=(300, 500), gutter=6):
    w = cols * cell[0] + (cols + 1) * gutter
    h = rows * cell[1] + (rows + 1) * gutter
    img = Image.new("RGB", (w, h), "black")
    colours = [(200, 60, 40), (240, 180, 40), (120, 70, 40), (220, 120, 30)]
    for r in range(rows):
        for c in range(cols):
            i = r * cols + c
            img.paste(_product(*cell, colours[i % 4], i), (gutter + c * (cell[0] + gutter), gutter + r * (cell[1] + gutter)))
    return img


def _data_url(img):
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def test_a_2x2_grid_splits_into_its_four_cells_in_reading_order():
    cells = pr.split_grid(_grid())
    assert len(cells) == 4
    assert all(abs(c.width - 300) <= 2 and abs(c.height - 500) <= 2 for c in cells)


def test_a_single_photo_stays_one_picture():
    cells = pr.split_grid(_product(600, 800, (150, 90, 60), 1))
    assert len(cells) == 1


def test_a_product_on_a_plain_backdrop_is_one_picture_not_split():
    img = Image.new("RGB", (800, 1000), (245, 245, 245))
    img.paste(_product(260, 700, (120, 70, 40), 2), (270, 150))
    assert len(pr.split_grid(img)) == 1


def test_flat_bars_and_thin_strips_are_not_taken_for_products():
    img = _grid()
    framed = Image.new("RGB", (img.width, img.height + 120), "black")
    framed.paste(img, (0, 60))  # black phone bars above and below
    assert len(pr.split_grid(framed)) == 4


def test_small_pictures_are_enlarged_for_reading_and_large_ones_left_alone():
    assert max(pr.enlarge_for_reading(Image.new("RGB", (258, 607))).size) == pr.READ_LONG_SIDE
    big = Image.new("RGB", (2000, 3000))
    assert pr.enlarge_for_reading(big).size == (2000, 3000)


def _vision_reply(payload):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])


def test_only_the_products_the_slide_names_are_used_in_its_order():
    reply = _vision_reply({
        "pictures": [{"n": 1, "product": "Date & Sesame Snack"}, {"n": 2, "product": "Date Biscuit"},
                     {"n": 3, "product": "Date & Tamarind Drink"}, {"n": 4, "product": "Date Granola"}],
        "use": [2, 1, 3],
    })
    with patch("app.services.AIService.client") as client:
        client.chat.completions.create.return_value = reply
        out = asyncio.run(pr.products_for_post(
            _data_url(_grid()), "Date Biscuits, Date & Sesame Snack, and Tamarind Drink"))
    assert [p["name"] for p in out] == ["Date Biscuit", "Date & Sesame Snack", "Date & Tamarind Drink"]


def test_the_chooser_ignores_bad_numbers_duplicates_and_empty_pictures():
    reply = _vision_reply({"pictures": [{"n": 1, "product": "A"}, {"n": 2, "product": None}],
                           "use": [9, 1, 1, 2, "x"]})
    with patch("app.services.AIService.client") as client:
        client.chat.completions.create.return_value = reply
        out = asyncio.run(pr.products_for_post(_data_url(_grid()), "A"))
    assert [p["name"] for p in out] == ["A"]


def test_a_chooser_failure_means_the_upload_is_used_as_before():
    with patch("app.services.AIService.client") as client:
        client.chat.completions.create.side_effect = RuntimeError("down")
        assert asyncio.run(pr.products_for_post(_data_url(_grid()), "anything")) == []


def test_a_single_photo_needs_no_vision_call():
    with patch("app.services.AIService.client") as client:
        out = asyncio.run(pr.products_for_post(_data_url(_product(600, 800, (150, 90, 60), 3)), "x"))
        client.chat.completions.create.assert_not_called()
    assert len(out) == 1 and out[0]["name"] == ""


def test_the_second_label_check_corrects_a_misread_digit():
    spec = {"product_type": "drink bottle", "label": {
        "present": True, "text_lines": ["Date & Tamarind Drink", "+234 817 696 4164", "+234 706 648 5453"]}}
    fixed = ["Date & Tamarind Drink", "+234 817 696 4164", "+234 706 648 5458", "www.mvdates.com"]
    replies = [json.dumps(spec), json.dumps({"lines": fixed, "changed": ["5453 -> 5458", "added website"]})]
    with patch.object(ProductAnalysisService, "_ask_vision", AsyncMock(side_effect=replies)), \
         patch.object(ProductAnalysisService, "_enlarged", AsyncMock(return_value="data:image/png;base64,AA")):
        out = asyncio.run(ProductAnalysisService.analyze_product_forensically("data:image/png;base64,AA"))
    assert out["label"]["text_lines"] == fixed


def test_a_label_check_that_drops_lines_is_ignored():
    lines = ["Line one", "Line two", "Line three", "Line four"]
    spec = {"label": {"present": True, "text_lines": lines}}
    replies = [json.dumps(spec), json.dumps({"lines": ["Line one"]})]
    with patch.object(ProductAnalysisService, "_ask_vision", AsyncMock(side_effect=replies)), \
         patch.object(ProductAnalysisService, "_enlarged", AsyncMock(return_value="u")):
        out = asyncio.run(ProductAnalysisService.analyze_product_forensically("u"))
    assert out["label"]["text_lines"] == lines


def test_the_spec_no_longer_forbids_what_the_description_missed():
    block = ProductAnalysisService.build_preservation_block({
        "label": {"present": True, "text_lines": ["Date & Tamarind Drink"],
                  "label_design": "red text in a yellow oval, tamarind and dates illustrated below"}},
        heading="PRODUCT 3 OF 3: Date & Tamarind Drink (reference image 3)")
    assert block.startswith("=== PRODUCT 3 OF 3: Date & Tamarind Drink (reference image 3) ===")
    assert "Label design: red text in a yellow oval" in block
    assert "not specified above" not in block
    assert "even if this description missed it" in block


def test_no_heading_keeps_the_old_title():
    block = ProductAnalysisService.build_preservation_block({"label": {"present": False}})
    assert block.startswith("=== PRODUCT REPRODUCTION SPECIFICATION ===")


async def _generate_with(picked):
    from app.agents.social_media_manager.services.image_content_service import ImageContentService
    calls = {}

    async def fake_dalle(prompt, size, reference_image=None, reference_images=None, image_model=None):
        calls.update(prompt=prompt, reference_image=reference_image, reference_images=reference_images)
        w, h = map(int, size.split("x"))
        return {"success": True, "url": _data_url(Image.new("RGB", (w, h), (10, 120, 200)))}

    spec = {"product_type": "pack", "label": {"present": True, "text_lines": ["Name"]}}
    with patch.dict("os.environ", {"LABEL_PUTBACK": "0"}), \
         patch("app.utils.background_removal.remove_background", new=AsyncMock(return_value="data:image/png;base64,AA")), \
         patch.object(ImageContentService, "_call_dalle_api", new=fake_dalle), \
         patch.object(pr, "products_for_post", new=AsyncMock(return_value=picked)), \
         patch.object(ProductAnalysisService, "analyze_product_forensically", new=AsyncMock(return_value=spec)) as forensic:
        result = await ImageContentService._generate_platform_image(
            platform="instagram", content="Date Biscuits, Date & Sesame Snack, and Tamarind Drink",
            seed_content="Snacks carousel", brand_context={"brand_name": "Macariusville"},
            reference_image="https://example.com/upload.png", slide_index=2, total_slides=3,
        )
    return result, calls, forensic


def test_a_slide_naming_three_grid_products_gets_three_references_and_three_specs():
    picked = [{"image": _product(300, 500, (200, 60, 40), i), "name": n}
              for i, n in enumerate(["Date Biscuit", "Date & Sesame Snack", "Date & Tamarind Drink"])]
    result, calls, forensic = asyncio.run(_generate_with(picked))
    assert result["status"], result
    assert calls["reference_image"] is None and len(calls["reference_images"]) == 3
    assert forensic.await_count == 3  # each label read on its own
    assert "=== THE PRODUCTS IN THIS IMAGE ===" in calls["prompt"]
    for i, n in enumerate(["Date Biscuit", "Date & Sesame Snack", "Date & Tamarind Drink"]):
        assert f"PRODUCT {i + 1} OF 3: {n} (reference image {i + 1})" in calls["prompt"]
    sent = Image.open(io.BytesIO(base64.b64decode(calls["reference_images"][0].split(",", 1)[1])))
    assert max(sent.size) == pr.READ_LONG_SIDE  # enlarged, not the small screenshot crop


def test_one_product_from_a_grid_sends_just_that_product():
    picked = [{"image": _product(258, 607, (120, 70, 40), 7), "name": "Date & Tamarind Drink"}]
    result, calls, forensic = asyncio.run(_generate_with(picked))
    assert result["status"]
    assert not calls["reference_images"]
    sent = Image.open(io.BytesIO(base64.b64decode(calls["reference_image"].split(",", 1)[1])))
    assert max(sent.size) == pr.READ_LONG_SIDE
    assert "phone-screen buttons" in calls["prompt"]
    forensic.assert_awaited_once()


def test_a_plain_photo_works_as_before():
    picked = [{"image": _product(600, 800, (150, 90, 60), 8), "name": ""}]
    result, calls, forensic = asyncio.run(_generate_with(picked))
    assert result["status"]
    assert calls["reference_image"] == "data:image/png;base64,AA"  # the background-removed cut-out
    assert "THE PRODUCTS IN THIS IMAGE" not in calls["prompt"] and "phone-screen" not in calls["prompt"]


def test_each_picked_product_has_its_label_looked_for_while_the_image_is_made():
    from app.agents.social_media_manager.services import label_restore
    from app.agents.social_media_manager.services.image_content_service import ImageContentService
    picked = [{"image": _product(300, 500, (200, 60, 40), i), "name": n} for i, n in enumerate(["A", "B"])]
    seen = {}

    async def fake_put_back(resp, products):
        seen["names"] = [p["name"] for p in products]
        seen["boxes"] = await asyncio.gather(*[p["box"] for p in products])
        return resp

    async def run():
        with patch.dict("os.environ", {"LABEL_PUTBACK": "1"}), \
             patch.object(label_restore, "label_box", return_value=(0.1, 0.2, 0.9, 0.8)), \
             patch.object(ImageContentService, "_put_back_labels", new=fake_put_back), \
             patch("app.utils.background_removal.remove_background", new=AsyncMock(return_value="data:image/png;base64,AA")), \
             patch.object(ImageContentService, "_call_dalle_api",
                          new=AsyncMock(return_value={"success": True, "url": _data_url(Image.new("RGB", (64, 64)))})), \
             patch.object(pr, "products_for_post", new=AsyncMock(return_value=picked)), \
             patch.object(ProductAnalysisService, "analyze_product_forensically", new=AsyncMock(return_value={})):
            return await ImageContentService._generate_platform_image(
                platform="instagram", content="A and B", seed_content="A and B",
                brand_context={"brand_name": "X"}, reference_image="https://example.com/u.png")

    assert asyncio.run(run())["status"]
    assert seen["names"] == ["A", "B"]
    assert seen["boxes"] == [(0.1, 0.2, 0.9, 0.8)] * 2
