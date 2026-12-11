"""Every style that should carry the ad's button does, without covering or losing anything, and goes
back to the ad it made before when there's no room."""
import asyncio
import io
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

from app.agents.jane_ads import vsg01_orchestrator as v
from app.agents.jane_ads.ad_formats import price_led_offer, text_only
from app.agents.jane_ads.ad_formats.legibility import check_legibility
from app.agents.jane_ads.ad_formats.tokens import PLACEHOLDER_TOKENS as T
from app.agents.social_media_manager.services.document_renderer_service import DocumentRendererService as R

BUTTON = {"text": "Learn More", "contact": "urisocial.com", "icon": "arrow-right"}
BC = {"_ad_button": BUTTON, "logo_position": "bottom_left"}
LOGO, PHOTO = "https://x.test/logo.png", "https://x.test/photo.png"
REAL_LOOK = v._logo_look
LOOK = AsyncMock(return_value="as_is")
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
    "SEED-083": {"_content_censored_item": {"reveal_text": "Friday 18 December, 6pm", "teaser": "Our new watch",
                                            "what_is_obscured": "the new design"},
                 "_fitted_photo": (PHOTO, Image.new("RGB", (1080, 733))), "_locate_reveal_region": (300, 200, 300, 200)},
}


def make(fid, **kw):
    patches = [patch.object(v, name, new=AsyncMock(return_value=value)) for name, value in CONTENT[fid].items()]
    patches += [patch.object(v, "generate_scene", new=AsyncMock(return_value=PHOTO)),
                patch.object(v, "_generate_elegant_background", new=AsyncMock(return_value=PHOTO)),
                patch.object(v, "verify_skin_rendering", new=AsyncMock(
                    return_value={"contains_person": False, "matches_target_range": True})),
                patch.object(v, "_logo_look", new=LOOK)]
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
def test_the_style_has_the_button_one_logo_and_nothing_in_its_row(fid):
    doc = make(fid)
    assert words(doc).count("Learn More") == 1
    assert check_legibility(doc, T) == []
    assert sum(1 for l in doc["layers"] if l["type"] == "brand_asset") == 1
    assert (doc["canvas"]["width"], doc["canvas"]["height"]) == (1080, 1080)
    button = next(l for l in doc["layers"] if l.get("content") == "Learn More")
    for layer in doc["layers"]:  # nothing the style itself says or shows reaches down into the button's row
        if layer["type"] == "text" and layer["content"] not in ("Learn More", "urisocial.com"):
            assert layer["y"] + layer["font_size"] < button["y"] - 40, layer
        if layer["type"] in ("composited_product", "ai_generated_background"):
            assert layer.get("fit"), "a photo would be squashed into the shorter layout"


def behind(doc, x, y):
    """The colour or picture seen at a point, ignoring words and fades."""
    over = [l for l in doc["layers"] if l.get("width") and l.get("height") and l.get("shape") != "vgradient"
            and l["type"] in ("shape", "composited_product", "ai_generated_background")
            and l["x"] <= x <= l["x"] + l["width"] and l["y"] <= y < l["y"] + l["height"]]
    top = max(over, key=lambda l: l["z_index"], default=None)
    return (top.get("fill_color") or top["type"]) if top else doc["canvas"]["background_color"]


@pytest.mark.parametrize("fid", sorted(CONTENT))
def test_the_button_is_in_the_design_not_on_a_strip_of_its_own(fid):
    doc = make(fid)
    row = next(l for l in doc["layers"] if l.get("content") == "urisocial.com")["y"]
    # Straight up from the gap beside the website, the same colour goes on past the button's row.
    assert behind(doc, 450, row) == behind(doc, 450, row - 62)
    if fid in ("SEED-075", "SEED-081", "SEED-097"):  # a card on a background: inside the card, background clean
        card = max((l for l in doc["layers"] if l.get("shape") == "rounded_rect"), key=lambda l: l["width"] * l["height"])
        assert card["y"] < row < card["y"] + card["height"] < 1080
        assert abs(card["y"] - (1080 - card["y"] - card["height"])) <= 2
        assert not [l for l in doc["layers"] if l.get("shape") == "vgradient"]


@pytest.mark.parametrize("marks,ground,look", [
    ((205, 27, 120), "#FFFFFF", "as_is"), ((205, 27, 120), "#A31961", "tint"), ((255, 255, 255), "#FFFFFF", "tint"),
    ((255, 255, 255), "#12355B", "as_is")])
def test_the_logo_can_always_be_read(marks, ground, look):
    logo = Image.new("RGBA", (200, 100), (0, 0, 0, 0))
    logo.paste(marks + (255,), (20, 20, 180, 60))
    buf = io.BytesIO()
    logo.save(buf, "PNG")
    with patch.object(v, "_image_bytes", new=AsyncMock(return_value=buf.getvalue())):
        assert asyncio.run(REAL_LOOK("u", ground)) == look


def test_a_badge_logo_keeps_its_detail_on_a_plate():
    logo = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    logo.paste((160, 25, 95, 255), (20, 20, 180, 180))
    logo.paste((255, 255, 255, 255), (50, 50, 120, 150))
    buf = io.BytesIO()
    logo.save(buf, "PNG")
    with patch.object(v, "_image_bytes", new=AsyncMock(return_value=buf.getvalue())):
        assert asyncio.run(REAL_LOOK("u", "#A31961")) == "plate"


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


@pytest.mark.parametrize("line,shown,expected", [
    ("Order now. Pay on delivery", (), "Pay on delivery"),
    ("Order now, pay on delivery.", (), "Pay on delivery"),
    ("Order now. Pay on delivery", ("Pay on delivery",), None),
    ("Message us on WhatsApp today!", (), None),
    ("Start today", (), None),
    ("Free delivery this week", (), "Free delivery this week"),
    ("Now ₦3,500.50 each", (), "Now ₦3,500.50 each"),
])
def test_only_the_words_the_button_repeats_are_dropped(line, shown, expected):
    assert v._action_beside_button(line, True, *shown) == expected


def test_an_offer_said_twice_is_shown_once():
    reply = {"offer_text": "White wrist watch, free delivery in Lagos!", "price_or_terms": "Free delivery in Lagos"}
    with patch.object(v, "_call_content_model", new=AsyncMock(return_value=reply)):
        assert asyncio.run(v._content_offer("Uri", "retail", "d"))["price_or_terms"] is None
    reply.update(offer_text="Two for ₦15,000", price_or_terms="5,000")
    with patch.object(v, "_call_content_model", new=AsyncMock(return_value=reply)):
        assert asyncio.run(v._content_offer("Uri", "retail", "d"))["price_or_terms"] == "5,000"
    reply["price_or_terms"] = "₦15,000 only"
    with patch.object(v, "_call_content_model", new=AsyncMock(return_value=reply)):
        assert asyncio.run(v._content_offer("Uri", "retail", "d"))["price_or_terms"] == "₦15,000 only"


def test_a_two_line_offer_with_a_price_still_has_room_for_the_button():
    offer = {"offer_text": "Rock a white wrist watch from Uri Social, free delivery", "price_or_terms": "₦15,000"}
    with patch.dict(CONTENT["SEED-074"], {"_content_offer": offer}):
        assert "Learn More" in words(make("SEED-074"))


def test_without_a_button_photos_still_keep_their_shape():
    def build(size, logo, strip):
        if strip:
            raise ValueError("too tall")
        return price_led_offer.build_document(PHOTO, "₦15,000", canvas_size=size, tokens=T)
    doc = asyncio.run(v._with_button(build, "Uri", T, LOGO, BC))
    assert [l["fit"] for l in doc["layers"] if l["type"] == "composited_product"] == ["whole"]


def test_the_top_of_a_face_photo_is_never_cut_and_the_band_stays_under_the_chin():
    doc = make("SEED-082")
    photo = next(l for l in doc["layers"] if l["type"] == "composited_product")
    band = next(l for l in doc["layers"] if l["type"] == "shape" and 60 < l["height"] < 120)
    assert band["y"] / photo["height"] * photo["keep_top"] == pytest.approx(0.72, abs=0.01)
    assert band["y"] + band["height"] <= photo["height"]
    tall = Image.new("RGB", (900, 1350), (90, 60, 40))
    tall.paste((250, 250, 250), (0, 0, 900, 30))
    out = R._whole_photo(tall, photo["width"], photo["height"], photo["keep_top"]).convert("RGB")
    assert min(out.getpixel((540, 8))) > 230


@pytest.mark.parametrize("size", [(1080, 500), (537, 848)])
def test_no_line_shows_where_a_whole_photo_ends(size):
    import numpy as np
    photo = Image.new("RGB", (1000, 1000), (70, 90, 160))
    photo.paste((240, 240, 240), (300, 300, 700, 700))
    out = np.asarray(R._whole_photo(photo, *size).convert("RGB")).astype(int)
    rim = out[10] if size[0] > size[1] else out[:, 10]
    assert abs(np.diff(rim, axis=0)).max() <= 3
    assert tuple(out[size[1] // 2, size[0] // 2]) == (240, 240, 240)


def test_bold_comparison_words_stay_inside_their_card():
    from app.agents.jane_ads.ad_formats import us_vs_them
    from app.agents.jane_ads.ad_formats._text_metrics import text_width
    doc = us_vs_them.build_document([("Inbox", "Checking apps one by one", "WhatsApp, Instagram, Facebook together"),
                                     ("Replies", "Replying when you remember", "Messages ready in one place")], tokens=T)
    card = next(l for l in doc["layers"] if l.get("corner_radius") == 20)
    for l in doc["layers"]:
        if l["type"] == "text" and l["x"] >= card["x"]:
            for line in l["content"].split("\n"):
                assert l["x"] + text_width(line, l["font_size"], l.get("font_weight", 400)) <= card["x"] + card["width"] - 8


def test_the_receipts_dots_stop_before_the_price():
    from app.agents.jane_ads.ad_formats import receipt
    from app.agents.jane_ads.ad_formats._text_metrics import text_width
    doc = receipt.build_document([("Tray", "₦1,125,000"), ("Chops", "₦500")], "Total", "₦1,125,500", tokens=T)
    dots = [l for l in doc["layers"] if l.get("dashed")]
    prices = [l for l in doc["layers"] if l.get("text_align") == "ra"][:2]
    assert len(dots) == 2
    for line, price in zip(dots, prices):
        assert line["x2"] < price["x"] - text_width(price["content"], price["font_size"])


def test_wrapped_centred_lines_are_each_centred():
    from app.agents.jane_ads.ad_formats import text_only
    doc = text_only.build_document("Every customer message in one place", "WhatsApp and more", tokens=T)
    assert all(l["line_align"] == "center" for l in doc["layers"] if l.get("text_align") == "ma")


def test_a_see_through_generated_image_is_laid_on_white():
    import base64
    import io
    from app.agents.social_media_manager.services.image_content_service import ImageContentService as I

    def b64(im):
        buf = io.BytesIO()
        im.save(buf, "PNG")
        return base64.b64encode(buf.getvalue()).decode()
    im = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    im.paste((200, 20, 120, 255), (16, 16, 48, 48))
    out = Image.open(io.BytesIO(base64.b64decode(I._opaque_b64(b64(im))))).convert("RGB")
    assert min(out.getpixel((2, 2))) > 250 and out.getpixel((32, 32))[0] > 180
    solid = b64(Image.new("RGB", (8, 8), "red"))
    assert I._opaque_b64(solid) == solid


def test_new_images_are_asked_for_solid_and_a_refusal_is_not_fatal():
    from app.agents.social_media_manager.services.image_content_service import ImageContentService as I
    calls = []

    class Refused(Exception):
        status_code = 400

    def fn(**kw):
        calls.append(kw)
        if "background" in kw:
            raise Refused("Unknown parameter: 'background'")
        return "image"
    assert I._gpt2_call(fn, "1024x1024", "1024x1024", prompt="p", background="opaque") == "image"
    assert [("background" in c, c["prompt"]) for c in calls] == [(True, "p"), (False, "p")]


def test_something_running_off_the_photo_is_cut_by_the_ads_edge_not_in_mid_air():
    grey, strap = (220, 218, 218), (40, 40, 40)
    photo = Image.new("RGB", (600, 600), grey)
    photo.paste(strap, (300, 250, 600, 350))  # runs off the right
    out = R._whole_photo(photo, 1080, 600).convert("RGB")
    assert out.getpixel((1079, 300)) == strap
    assert max(abs(a - b) for a, b in zip(out.getpixel((200, 300)), grey)) <= 1
    flipped = R._whole_photo(photo.transpose(Image.Transpose.FLIP_LEFT_RIGHT), 1080, 600).convert("RGB")
    assert flipped.getpixel((0, 300)) == strap
    photo.paste(grey, (560, 0, 600, 600))  # nothing touches an edge: centred, with a clean surround
    out = R._whole_photo(photo, 1080, 600).convert("RGB")
    assert out.getpixel((600, 300)) == strap
    assert all(abs(a - b) <= 1 for x in (100, 850, 1000) for a, b in zip(out.getpixel((x, 300)), grey))
