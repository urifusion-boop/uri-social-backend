"""Every style that should carry the ad's button does, without covering or losing anything, and goes
back to the ad it made before when there's no room."""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

from app.agents.jane_ads import vsg01_orchestrator as v
from app.agents.jane_ads.ad_formats import cta_footer, price_led_offer, text_only
from app.agents.jane_ads.ad_formats.legibility import check_legibility
from app.agents.jane_ads.ad_formats.tokens import PLACEHOLDER_TOKENS as T
from app.agents.social_media_manager.services.document_renderer_service import DocumentRendererService as R

BUTTON = {"text": "Learn More", "contact": "urisocial.com", "icon": "arrow-right"}
BC = {"_ad_button": BUTTON, "logo_position": "bottom_left"}
LOGO, PHOTO = "https://x.test/logo.png", "https://x.test/photo.png"
OFFER = {"offer_text": "Free setup this week", "price_or_terms": "₦15,000 a month"}
QUOTE = {"quote": "I stopped losing orders", "attribution": "Amaka N.", "star_rating": 5}
CONTENT = {
    "SEED-075": {"_content_us_vs_them": [("Replies", "Hours later", "In minutes"), ("Orders", "Lost", "In one list"),
                                         ("Follow up", "You forget", "Reminders")]},
    "SEED-081": {"_content_receipt": {"items": [("Jollof tray", "₦25,000")], "total_label": "Total",
                                      "total_amount": "₦25,000"}},
    "SEED-093": {"_extract_real_quote": QUOTE},
    "SEED-082": {"_content_text_on_a_face": "I reply late no more"},
    "SEED-074": {"_extract_real_quote": QUOTE, "_content_offer": OFFER},
    "SEED-088": {"_content_starter_pack": {"items": [(x, x) for x in ("Stand", "Notebook", "Light")],
                                           "product_label": "Uri Social", "title": "The seller pack"},
                 "_cutout": PHOTO},
    "SEED-096": {"_content_price_led_offer": {"price": "₦15,000", "delivery_line": "24 hours", "payment_line": None,
                                              "action_line": "Order now", "was_price": None}},
    "SEED-097": {"_content_text_only": {"headline": "Every message in one place", "subline": None,
                                        "action_line": "Start today"}},
    "SEED-098": {"_content_work_in_progress": {"trade_activity": "sewing", "statement": "Done by hand",
                                               "nigerian_setting": v._NIGERIAN_SETTINGS[0]}},
    "SEED-078": {"_content_day1_day30": {"category": "repair_or_restoration", "day1_label": "Day 1",
                                         "day30_label": "Day 30"}},
    "SEED-101": {"_content_problems_vs_solution": {"problems": ["Late replies", "Lost orders", "Too many apps"],
                                                   "solutions": ["One inbox", "Orders kept", "Fast replies"]}},
}


def make(fid, **kw):
    patches = [patch.object(v, name, new=AsyncMock(return_value=value)) for name, value in CONTENT[fid].items()]
    patches += [patch.object(v, "generate_scene", new=AsyncMock(return_value=PHOTO)),
                patch.object(v, "_generate_elegant_background", new=AsyncMock(return_value=PHOTO)),
                patch.object(v, "verify_skin_rendering", new=AsyncMock(
                    return_value={"contains_person": False, "matches_target_range": True})),
                patch.object(v, "_logo_is_light", new=AsyncMock(return_value=False))]
    photo = None if fid in ("SEED-101",) else PHOTO
    extra = {"day30_photo_url": PHOTO} if fid == "SEED-078" else {}
    for p in patches:
        p.start()
    try:
        return asyncio.run(v._BUILDERS[fid]("Uri Social", "software", "d", T, photo_url=photo, brand_logo_url=LOGO,
                                            brand_context=BC, **extra, **kw))
    finally:
        for p in patches:
            p.stop()


def words(doc):
    return [l["content"] for l in doc["layers"] if l["type"] == "text"]


def test_every_button_style_is_covered_here():
    assert set(CONTENT) | {"SEED-080", "SEED-089"} == v._BUTTON_FORMAT_IDS


@pytest.mark.parametrize("fid", sorted(CONTENT))
def test_the_style_has_the_button_one_logo_and_nothing_under_the_strip(fid):
    doc = make(fid)
    assert words(doc).count("Learn More") == 1
    assert check_legibility(doc, T) == []
    assert sum(1 for l in doc["layers"] if l["type"] == "brand_asset") == 1
    top = doc["canvas"]["height"] - cta_footer.HEIGHT
    assert (doc["canvas"]["width"], doc["canvas"]["height"]) == (1080, 1080)
    strip_z = min(l["z_index"] for l in doc["layers"] if l.get("y") == top and l.get("height") == cta_footer.HEIGHT)
    for layer in doc["layers"]:
        if layer["z_index"] < strip_z and layer.get("height"):
            assert layer["y"] + layer["height"] <= top, layer
        if layer["type"] in ("composited_product", "ai_generated_background"):
            assert layer.get("fit"), "a photo would be squashed into the shorter layout"


def test_when_it_cannot_fit_the_ad_is_exactly_what_it_was():
    def build(size, logo, strip):
        if strip:
            raise ValueError("too tall")
        return text_only.build_document("Every message in one place", action_line="Start today", brand_logo_url=logo,
                                        canvas_size=size, tokens=T)
    doc = asyncio.run(v._with_button(build, "Uri", T, LOGO, BC))
    assert doc == text_only.build_document("Every message in one place", action_line="Start today",
                                           brand_logo_url=LOGO, tokens=T)


def test_the_styles_own_action_line_gives_way_to_the_button_unless_it_carries_a_number():
    assert "Order now" not in words(make("SEED-096"))
    assert v._action_beside_button("Call 0803 123 4567", True) == "Call 0803 123 4567"
    assert v._action_beside_button("Order now", False) == "Order now"


def test_styles_that_pass_for_something_else_get_no_button():
    assert not v._BUTTON_FORMAT_IDS & {"SEED-087", "SEED-106", "SEED-077"}


def test_a_whole_photo_keeps_its_shape():
    photo = Image.new("RGB", (900, 1200), (10, 120, 60))
    for x in range(900):
        photo.putpixel((x, 0), (255, 255, 255))
    out = R._whole_photo(photo, 1080, 540).convert("RGB")
    assert out.size == (1080, 540)
    assert out.getpixel((540, 270)) == (10, 120, 60)
    cut = Image.new("RGBA", (300, 600), (0, 0, 0, 0))
    cut.paste((200, 0, 0, 255), (50, 50, 250, 550))
    assert R._whole_photo(cut, 1080, 540).getpixel((5, 5))[3] == 0
