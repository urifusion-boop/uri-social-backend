"""Every style that should carry the ad's button does, without covering or losing anything, and goes
back to the ad it made before when there's no room."""
import asyncio
import io
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

from app.agents.jane_ads import vsg01_orchestrator as v
from app.agents.jane_ads.ad_formats import cta_footer, price_led_offer, text_only
from app.agents.jane_ads.ad_formats.legibility import check_legibility
from app.agents.jane_ads.ad_formats.tokens import PLACEHOLDER_TOKENS as T
from app.agents.social_media_manager.services.document_renderer_service import DocumentRendererService as R
from app.utils.fonts import text_width

BUTTON = {"text": "Learn More", "contact": "urisocial.com", "icon": "arrow-right"}
BC = {"_ad_button": BUTTON, "logo_position": "top_left", "logo_size": "large", "font_style": "modern_sans"}
LOGO, PHOTO = "https://x.test/logo.png", "https://x.test/photo.png"
REAL_LOOK = v._logo_look
LOOK = AsyncMock(return_value="as_is")
RENDER = AsyncMock(side_effect=OSError("no pictures in tests"))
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


def make(fid, bc=None, **kw):
    patches = [patch.object(v, name, new=AsyncMock(return_value=value)) for name, value in CONTENT[fid].items()]
    patches += [patch.object(v, "generate_scene", new=AsyncMock(return_value=PHOTO)),
                patch.object(v, "_generate_elegant_background", new=AsyncMock(return_value=PHOTO)),
                patch.object(v, "verify_skin_rendering", new=AsyncMock(
                    return_value={"contains_person": False, "matches_target_range": True})),
                patch.object(v, "_logo_look", new=LOOK)]
    if RENDER:
        patches.append(patch.object(R, "render_to_png", new=RENDER))
    photo = None if fid in ("SEED-101",) else PHOTO
    extra = {"day30_photo_url": PHOTO} if fid == "SEED-078" else {}
    for p in patches:
        p.start()
    try:
        return asyncio.run(v._BUILDERS[fid]("Uri Social", "software", "d", T, photo_url=photo, brand_logo_url=LOGO,
                                            brand_context=bc or BC, **extra, **kw))
    finally:
        for p in patches:
            p.stop()


def words(doc):
    return [l["content"] for l in doc["layers"] if l["type"] == "text"]


def test_every_button_style_is_covered_here():
    assert set(CONTENT) | {"SEED-080", "SEED-089"} == v._BUTTON_FORMAT_IDS == set(cta_footer.LOOKS)


def action(doc):
    return next(l for l in doc["layers"] if l["type"] == "text" and l["content"] in ("Learn More", "Learn more at "))


def box(l):
    if l["type"] != "text":
        return l["x"], l["y"], l["x"] + l["width"], l["y"] + l["height"]
    w = text_width(l["content"], l["font_family"], l["font_size"], l.get("font_weight", 400), l.get("tracking", 0))
    anchor = l.get("text_align") or "la"
    x = l["x"] - {"l": 0, "m": w / 2, "r": w}[anchor[0]]
    y = l["y"] - (l["font_size"] / 2 if anchor[1] == "m" else 0)
    return x, y, x + w, y + l["font_size"]


def hit(a, b):
    return a[0] < b[2] - 2 and b[0] < a[2] - 2 and a[1] < b[3] and b[1] < a[3]


POSITIONS = ["top_left", "top_center", "top_right", "bottom_left", "bottom_center", "bottom_right"]


@pytest.mark.parametrize("position", POSITIONS)
@pytest.mark.parametrize("fid", sorted(CONTENT))
def test_the_logo_is_where_the_playbook_says_and_nothing_overlaps(fid, position):
    doc = make(fid, {**BC, "logo_position": position})
    assert check_legibility(doc, T) == []
    assert (doc["canvas"]["width"], doc["canvas"]["height"]) == (1080, 1080)
    assert sum("earn" in w for w in words(doc) if w.startswith("Learn")) == 1
    logos = [l for l in doc["layers"] if l["type"] == "brand_asset"]
    assert len(logos) == 1
    middle_x, middle_y = logos[0]["x"] + logos[0]["width"] / 2, logos[0]["y"] + logos[0]["height"] / 2
    vertical, side = position.split("_")
    if fid != "SEED-081":  # a receipt's logo heads the receipt, on the chosen side
        assert (middle_y < 200) if vertical == "top" else (middle_y > 800)
    if not (side == "center" and vertical == "bottom"):  # there the words beside it decide the side
        assert {"left": middle_x < 300, "center": abs(middle_x - 540) < 5, "right": middle_x > 780}[side]
    assert logos[0]["height"] == int(56 * 1.3)  # "large"
    texts = [l for l in doc["layers"] if l["type"] == "text"]
    for i, one in enumerate(texts):
        x0, y0, x1, y1 = box(one)
        assert x0 >= 0 and y0 >= 0 and x1 <= 1080 and y1 <= 1080, one
        assert not hit(box(one), box(logos[0])), one
        assert not any(hit(box(one), box(other)) for other in texts[i + 1:]
                       if not (one.get("tracking") and other.get("tracking"))), one  # "your / problems" is set tight


@pytest.mark.parametrize("fid,button", [(f, look != "line") for f, look in sorted(cta_footer.LOOKS.items()) if f in CONTENT])
def test_only_ads_that_ask_people_to_act_get_a_button(fid, button):
    doc = make(fid)
    pills = [l for l in doc["layers"] if l.get("shape") == "rounded_rect" and l["height"] == cta_footer.PILL_H]
    assert len([p for p in pills if p["y"] <= action(doc)["y"] <= p["y"] + p["height"]]) == int(button)


def test_words_are_in_the_playbooks_fonts():
    doc = make("SEED-096", {**BC, "primary_font": "geometric_bold", "secondary_font": "rounded_friendly"})
    fonts = {l["content"]: l["font_family"] for l in doc["layers"] if l["type"] == "text"}
    assert fonts["₦15,000"] == "Montserrat" and "Nunito" in fonts.values() and "Arial" not in fonts.values()
    assert {l["font_family"] for l in make("SEED-093")["layers"] if l["type"] == "text"} == {"Inter"}


def test_the_workers_head_is_never_cut_off():
    """Seen on staging 2026-12-11: the picture lost its top, and the tailor's head with it."""
    photo = next(l for l in make("SEED-098")["layers"] if l["type"] == "ai_generated_background")
    assert (photo["y"], photo["width"], photo["height"], photo["focus"]) == (0, 1080, 1080, (0.5, 0.0))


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
    row = action(doc)["y"]
    if cta_footer.LOOKS[fid] == "under":  # on the picture, close under the card, never in it
        card = max((l for l in doc["layers"] if l.get("shape") == "rounded_rect"), key=lambda l: l["width"] * l["height"])
        assert card["y"] + card["height"] + 32 == row - cta_footer.PILL_H // 2
        assert behind(doc, 60, row) == "ai_generated_background"
    else:  # the same colour goes on past the row
        assert behind(doc, 1070, row) == behind(doc, 1070, row - 40)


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


def test_a_badge_logo_keeps_its_detail_with_nothing_behind_it():
    logo = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    logo.paste((160, 25, 95, 255), (20, 20, 180, 180))
    logo.paste((255, 255, 255, 255), (50, 50, 120, 150))
    buf = io.BytesIO()
    logo.save(buf, "PNG")
    with patch.object(v, "_image_bytes", new=AsyncMock(return_value=buf.getvalue())):
        assert asyncio.run(REAL_LOOK("u", "#A31961")) == "as_is"


def _logo_on(kind):
    from PIL import ImageDraw
    logo = Image.new("RGBA", (300, 200), {"see-through": (0, 0, 0, 0), "saved on white": (255, 255, 255, 255),
                                          "badge on white": (255, 255, 255, 255),
                                          "coloured card": (200, 20, 100, 255)}[kind])
    d = ImageDraw.Draw(logo)
    if kind == "badge on white":
        d.ellipse([20, 10, 280, 190], fill=(200, 20, 100, 255))
        d.rectangle([110, 80, 190, 120], fill=(255, 255, 255, 255))
    elif kind == "coloured card":
        d.rectangle([110, 80, 190, 120], fill=(255, 255, 255, 255))
    else:
        d.rectangle([40, 40, 260, 160], outline=(200, 20, 100, 255), width=14)
    return logo


@pytest.mark.parametrize("extra", [{}, {"tint": "#FFFFFF"}, {"plate": True}])
@pytest.mark.parametrize("kind", ["see-through", "saved on white", "badge on white", "coloured card"])
def test_no_white_patch_behind_the_logo_in_any_ad(kind, extra):
    ground = (40, 60, 120, 255)
    canvas = Image.new("RGBA", (400, 300), ground)
    with patch.object(R, "_fetch_image", new=AsyncMock(return_value=_logo_on(kind))):
        asyncio.run(R._render_asset(canvas, {"url": "u", "x": 50, "y": 50, "width": 300, "height": 200, **extra}))
    corners = {canvas.getpixel(p) for p in ((52, 52), (347, 52), (52, 247), (347, 247), (30, 150), (370, 150))}
    if kind == "coloured card":
        assert (200, 20, 100, 255) in corners and (255, 255, 255, 255) not in corners
    else:
        assert corners == {ground}
    middle = canvas.getpixel((200, 150))
    assert middle == (ground if kind in ("see-through", "saved on white") else (255, 255, 255, 255))


def test_when_it_cannot_fit_the_ad_is_still_made_whole():
    def build(size, logo, strip):
        if strip:
            raise ValueError("too tall")
        return text_only.build_document("Every message in one place", action_line="Start today", brand_logo_url=logo,
                                        canvas_size=size, tokens=T)
    doc = asyncio.run(v._with_button(build, "SEED-097", "Uri", T, LOGO, BC))
    assert words(doc) == ["Every message", "in one place", "Start today"]
    logo = next(l for l in doc["layers"] if l["type"] == "brand_asset")
    assert logo["x"] < 100 and logo["y"] < 100  # still where the brand chose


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
    doc = asyncio.run(v._with_button(build, "SEED-096", "Uri", T, LOGO, BC))
    assert [l["fit"] for l in doc["layers"] if l["type"] == "composited_product"] == ["whole"]


def test_the_face_has_the_ad_to_itself_above_one_slim_strip():
    doc = make("SEED-082")
    photo = next(l for l in doc["layers"] if l["type"] == "composited_product")
    strip = next(l for l in doc["layers"] if l.get("shape") == "rect")
    assert strip["height"] <= 170 and photo["height"] == strip["y"]
    said = next(l for l in doc["layers"] if l.get("content") == "I reply late no more")
    assert strip["y"] < said["y"] < 1080 and strip["y"] < action(doc)["y"] < 1080
    tall = Image.new("RGB", (900, 1350), (90, 60, 40))
    tall.paste((250, 250, 250), (0, 0, 900, 30))
    out = R._whole_photo(tall, photo["width"], photo["height"], photo["keep_top"], True).convert("RGB")
    assert min(out.getpixel((540, 8))) > 230 and min(out.getpixel((4, 8))) > 230


def test_a_longer_line_wraps_in_the_strip_instead_of_losing_the_button():
    with patch.dict(CONTENT["SEED-082"], {"_content_text_on_a_face": "I answer every customer before they ask twice"}):
        doc = make("SEED-082")
    assert "Learn More" in words(doc) and len([w for w in words(doc) if w.startswith(("I answer", "before"))]) >= 1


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


def test_the_old_way_stays_clear_of_the_winning_card():
    long = [("Messages", "Checking each app one by one all day", "One inbox"), ("Orders", "Writing in notebooks", "Saved")]
    with patch.dict(CONTENT, {"SEED-075": {"_content_us_vs_them": long}}):
        doc = make("SEED-075")
    card = max(l["x"] for l in doc["layers"] if l.get("shape") == "rounded_rect" and l["height"] > 100)
    left = [l for l in doc["layers"] if l["type"] == "text" and l["x"] < card and l["content"] in
            " ".join(v for row in long for v in row[:2])]
    assert left and all(box(l)[2] <= card - 20 for l in left)


@pytest.mark.parametrize("ground", ["#CD1B78", "#FCE1EE", "#E13C8C", "#17141A"])
def test_a_button_on_a_picture_stands_out_from_it(ground):
    from app.agents.jane_ads.ad_formats.brand_tokens import contrast_ratio, resolve_brand_tokens
    tokens = resolve_brand_tokens(["#CD1B78"])
    with patch.object(v, "_seen_behind", new=AsyncMock(return_value=(ground, False))), patch.dict(globals(), {"T": tokens}):
        doc = make("SEED-097")
    pill = next(l for l in doc["layers"] if l.get("shape") == "rounded_rect" and l["height"] == cta_footer.PILL_H)
    label = next(l for l in doc["layers"] if l["type"] == "text" and l["content"].startswith("Learn"))
    assert contrast_ratio(pill["fill_color"], ground) >= 2.2
    assert contrast_ratio(label["color"], pill["fill_color"]) >= 4.5


def test_getting_started_with_the_business_is_the_button_said_again():
    assert v._action_beside_button("Get started with Uri Social.", True, business_name="Uri Social") is None
    assert v._action_beside_button("Get started with ₦5,000.", True, business_name="Uri Social") == "Get started with ₦5,000."


def test_no_word_of_a_quote_is_left_alone_on_the_last_line():
    from app.agents.jane_ads.ad_formats._text_metrics import wrap_evenly, wrap_text
    text = "“I used to miss customer messages every day until my whole team started replying from it”"
    width = next(w for w in range(400, 1100, 2) if len(wrap_text(text, w, 44)[-1].split()) == 1)
    lines = wrap_evenly(text, width, 44)
    assert len(lines) == len(wrap_text(text, width, 44))
    assert len(lines[-1].split()) > 1 and " ".join(lines) == text


def test_the_product_is_in_its_starter_pack_once():
    items = [("a watch", "White watch"), ("a", "Notebook"), ("b", "Phone"), ("c", "Car keys")]
    assert [l for _, l in v._without_the_product(items, "White watch")] == ["Notebook", "Phone", "Car keys"]
    assert v._without_the_product(items[:3], "White watch") == items[:3]  # three must stay


def test_a_sleeve_at_the_edge_is_not_shown_twice():
    photo = Image.new("RGB", (600, 900), (120, 60, 50))
    assert R._above_the_shoulders(photo, 0.72) == 0.72
    photo.paste((80, 70, 200), (450, 620, 600, 900))  # a sleeve running off the right edge, from 69% down
    kept = R._above_the_shoulders(photo, 0.72)
    assert 0.64 <= kept < 0.69
    out = R._whole_photo(photo, 1080, 919, keep_top=0.72, mirror=True).convert("RGB")
    assert all(out.getpixel((x, 915))[2] < 120 for x in (5, 1000, 1075))
