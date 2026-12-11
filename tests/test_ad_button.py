"""The button drawn on an ad says where a tap really goes, in the owner's own button choice."""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app.agents.jane_ads import vsg01_orchestrator as v
from app.agents.jane_ads.ad_formats import cta_footer
from app.agents.jane_ads.ad_formats.tokens import PLACEHOLDER_TOKENS
from app.agents.jane_ads.destination import DestinationType as D, ad_button


@pytest.mark.parametrize("dest,cta,saved,expected", [
    (D.WEBSITE, "", {"website_url": "https://www.urisocial.com/pricing?x=1"}, ("Learn More", "urisocial.com")),
    (D.WEBSITE, "shop_now", {"website_url": "urisocial.com"}, ("Shop Now", "urisocial.com")),
    (D.WEBSITE, "", {}, ("Learn More", "")),
    (D.WHATSAPP, "", {"website_url": "urisocial.com"}, ("Message us on WhatsApp", "")),
    (D.WHATSAPP, "order_now", {}, ("Order on WhatsApp", "")),
    (D.INSTAGRAM_DM, "", {"instagram_username": "@uri"}, ("DM us on Instagram", "@uri")),
    (D.CUSTOM, "book_now", {"custom_url": "https://paystack.com/pay/abc"}, ("Book Now", "")),
])
def test_words_match_the_destination(dest, cta, saved, expected):
    button = ad_button(dest, cta, saved)
    assert (button["text"], button["contact"]) == expected


def box(layer):
    if layer["type"] == "icon":
        return layer["x"], layer["x"] + layer["size"]
    if layer["type"] == "text":
        return layer["x"], layer["x"] + cta_footer.text_width(
            layer["content"], layer["font_family"], layer["font_size"], layer["font_weight"])
    return layer["x"], layer["x"] + layer["width"]


@pytest.mark.parametrize("contact", ["urisocial.com", "a-very-long-business-name-indeed.com.ng", ""])
@pytest.mark.parametrize("position", [None, "bottom_left", "bottom_center", "bottom_right"])
@pytest.mark.parametrize("size", ["small", "large"])
@pytest.mark.parametrize("look", ["button", "line", "under"])
@pytest.mark.parametrize("button", [{"text": "Message us on WhatsApp", "icon": "whatsapp"},
                                    {"text": "Learn More", "icon": "arrow-right"}])
def test_nothing_in_the_row_overlaps_or_leaves_it(contact, position, size, look, button):
    logo = cta_footer.logo_layer("https://example.com/logo.png", position, size, 44, 1080) if position else None
    layers = cta_footer.row_layers({**button, "contact": contact}, "Uri Social",
                                   cta_footer.Place("#FFFFFF", 56, 1024, 1006), PLACEHOLDER_TOKENS, look, 0, logo)
    pill = next((l for l in layers if l.get("shape") == "rounded_rect"), None)
    boxes = [box(l) for l in layers]
    assert min(b[0] for b in boxes) >= 55 and max(b[1] for b in boxes) <= 1025
    inside = []
    if pill:
        assert pill["height"] == cta_footer.PILL_H <= 60  # compact
        inside = [b for l, b in zip(layers, boxes) if l is not pill and l["type"] != "brand_asset"
                  and box(pill)[0] <= b[0] <= box(pill)[1]]
        assert all(b[0] >= box(pill)[0] + 20 and b[1] <= box(pill)[1] - 20 for b in inside)
    rest = sorted(b for l, b in zip(layers, boxes) if b not in inside)
    assert all(a[1] <= b[0] + 1 for a, b in zip(rest, rest[1:]))


def test_the_slim_line_reads_as_a_sentence():
    assert cta_footer.said_as_a_line({"text": "Learn More", "contact": "urisocial.com", "icon": "arrow-right"}) == (
        "Learn more at ", "urisocial.com")
    assert cta_footer.said_as_a_line({"text": "Message us on WhatsApp", "contact": "", "icon": "whatsapp"}) == (
        "", "Message us on WhatsApp")


def test_the_ads_own_destination_reaches_the_style():
    """The wizard's choice for this ad wins over the brand's saved one; the website comes from what's saved."""
    class Strategy:
        strategy_id = "SEED-089"
    seen = {}

    async def render(strategy, name, category, description, brand_context, **kw):
        seen.update(brand_context["_ad_button"])
        return {"png_bytes": b"", "format_id": "SEED-089", "attributes": {}}

    saved = {"destination_type": "whatsapp", "destination_cta": "contact_us", "website_url": "urisocial.com"}
    with patch.object(v, "select_ranked_ad_formats", new=AsyncMock(return_value=[Strategy()])), \
            patch.object(v, "render_vsg01_creative", new=render), \
            patch("app.agents.jane_ads.destination.get_brand_destination", new=AsyncMock(return_value=saved)):
        asyncio.run(v.select_and_render_vsg01_creative(
            None, "Uri", "software", "d", {}, forced_format_id="SEED-089",
            destination_type="website", destination_cta="sign_up", brand_id="b1"))
    assert (seen["text"], seen["contact"]) == ("Sign Up", "urisocial.com")
