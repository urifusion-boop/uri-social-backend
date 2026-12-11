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


@pytest.mark.parametrize("contact", ["urisocial.com", "a-very-long-business-name-indeed.com.ng", ""])
@pytest.mark.parametrize("logo", [None, "https://example.com/logo.png"])
@pytest.mark.parametrize("side", ["bottom_left", "top_right"])
@pytest.mark.parametrize("size", ["small", "large"])
def test_nothing_beside_the_button_overlaps_or_leaves_its_place(contact, logo, side, size):
    layers, _ = cta_footer.footer_layers(
        {"text": "Message us on WhatsApp", "contact": contact, "icon": "whatsapp"}, "Uri Social", logo,
        cta_footer.Place("#FFFFFF", 56, 1024, 1012), PLACEHOLDER_TOKENS, 0, logo_position=side, logo_size=size)
    boxes = []
    for l in layers:
        if l["type"] == "shape" or l["type"] == "brand_asset":
            boxes.append((l["x"], l["x"] + l["width"]))
        elif l["type"] == "text" and l["content"] != "Message us on WhatsApp":
            w = cta_footer.text_width(l["content"], cta_footer.FAMILY, l["font_size"], l["font_weight"])
            boxes.append((l["x"] - w, l["x"]) if l["text_align"] == "rm" else (l["x"], l["x"] + w))
    boxes.sort()
    assert boxes[0][0] >= cta_footer.PAD - 1 and boxes[-1][1] <= 1080 - cta_footer.PAD + 1
    assert all(a[1] < b[0] for a, b in zip(boxes, boxes[1:]))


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
