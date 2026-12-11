"""
Humour / Cartoon (VSG-01 v3 §2.12) — the human-review gate this format
has and no other format in the library does, and the ad around the joke:
one line above the cartoon and the ad's button below it, never over it.
"""
import inspect

import pytest

from app.agents.jane_ads.ad_formats.humour_cartoon import (
    FORMAT,
    HumanReviewRequired,
    art_size,
    build_document,
    _illustration_prompt,
)
from app.agents.jane_ads.ad_formats.legibility import check_legibility
from app.agents.jane_ads.ad_formats.tokens import PLACEHOLDER_TOKENS
from app.agents.jane_ads.visual_slots import InvalidSlotValue

ILLUSTRATION_URL = "https://example.com/cartoon.png"
BUTTON = {"text": "Learn More", "contact": "urisocial.com", "icon": "arrow-right"}


def build(**kw):
    args = {"headline": "Still replying to everyone by hand?", "button": BUTTON, "human_reviewed": True,
            "business_name": "Uri Social", **kw}
    return build_document(ILLUSTRATION_URL, **args)


def words(doc):
    return [l["content"] for l in doc["layers"] if l["type"] == "text"]


class TestFormatDefinition:
    def test_generate_only_asset_source_l2_l4(self):
        assert FORMAT.asset_source == "generate"
        assert FORMAT.layers_used == "L2-L4"
        assert FORMAT.requires == []


class TestIllustrationPrompt:
    def test_describes_a_single_panel_cartoon(self):
        prompt = _illustration_prompt(
            "a customer waiting so long a plant grows on their doorstep",
            "a residential estate gate",
        )
        assert "Single-panel cartoon illustration" in prompt
        assert "one single clear visual punchline" in prompt
        assert "a residential estate gate" in prompt

    def test_rejects_a_setting_outside_the_controlled_vocabulary(self):
        with pytest.raises(InvalidSlotValue):
            _illustration_prompt("a joke", "Lekki, Lagos")


class TestHumanReviewGuard:
    def test_false_is_rejected(self):
        with pytest.raises(HumanReviewRequired):
            build(human_reviewed=False)

    def test_true_is_accepted(self):
        doc = build()
        assert doc is not None

    def test_has_no_default_value(self):
        """Structural, not just documented — the one format in this
        library where §5's 'no human sees the asset before it ships'
        framing is explicitly overridden."""
        param = inspect.signature(build_document).parameters["human_reviewed"]
        assert param.default is inspect.Parameter.empty


class TestBuildDocument:
    def test_the_ad_has_a_headline_the_button_and_the_website(self):
        """Live-reported 2026-12-10: the cartoon came out with no words on it at all."""
        text = words(build())
        assert " ".join(text[:-2]) == "Still replying to everyone by hand?"
        assert text[-2:] == ["Learn More", "urisocial.com"]

    def test_the_business_is_named_when_there_is_no_website_to_show(self):
        text = words(build(button={"text": "Message us on WhatsApp", "contact": "", "icon": "whatsapp"}))
        assert text[-2:] == ["Message us on WhatsApp", "Uri Social"]

    def test_nothing_is_laid_over_the_cartoon(self):
        doc = build()
        art = next(l for l in doc["layers"] if l["type"] == "ai_generated_background")
        assert (art["width"], art["height"]) == art_size()
        assert art["y"] + art["height"] == 1080  # the picture runs to the edge, with no strip under it
        for layer in doc["layers"]:
            if layer is not art and layer["y"] >= art["y"]:
                assert layer["y"] > art["y"] + art["height"] * 0.6, layer
                assert layer["type"] != "shape" or layer.get("shape") == "vgradient" or layer["width"] < 700, layer

    def test_a_wrapped_headline_never_leaves_one_word_alone(self):
        lines = words(build())[:-2]
        assert len(lines) == 2 and all(len(l.split()) > 1 for l in lines)

    def test_a_headline_too_long_to_read_is_refused(self):
        with pytest.raises(ValueError):
            build(headline="This headline goes on and on and on until nobody could possibly read it on a phone at all")

    def test_passes_its_own_legibility_self_check(self):
        doc = build()
        assert check_legibility(doc, PLACEHOLDER_TOKENS) == []
