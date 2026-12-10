"""
Problem / Solution (VSG-01 v3 §2.3) — build_document structural
correctness, the one picture cut into two scenes of the same person, and
the button strip.
"""
import pytest

import io

import numpy as np
from PIL import Image

from app.agents.jane_ads.ad_formats import cta_footer
from app.agents.jane_ads.ad_formats.brand_tokens import bold_panel_colors
from app.agents.jane_ads.ad_formats.legibility import check_legibility
from app.agents.jane_ads.ad_formats.problem_solution import (
    FORMAT,
    PanelsNotFound,
    TextOverflowsScrim,
    build_document,
    panels_prompt,
    photo_area,
    split_panels,
)
from app.agents.jane_ads.ad_formats.tokens import PLACEHOLDER_TOKENS
from app.agents.jane_ads.visual_slots import InvalidSlotValue

PROBLEM_URL = "https://example.com/problem.png"
SOLUTION_URL = "https://example.com/solution.png"
LOGO_URL = "https://example.com/logo.png"
BUTTON = {"text": "Learn More", "contact": "urisocial.com", "icon": "arrow-right"}


def prompt(**kw):
    return panels_prompt(**{"character": "a woman trader of about 35 in a blue ankara top",
                            "problem_situation": "losing customers to network downtime",
                            "solution_situation": "serving customers without interruption",
                            "nigerian_setting": "a roadside food stand", **kw})


def doc(**kw):
    return build_document(**{"problem_image_url": PROBLEM_URL, "solution_image_url": SOLUTION_URL,
                             "problem_text": "Messages pile up; sales slip away",
                             "solution_text": "Stay online, keep every sale", "button": BUTTON, **kw})


def picture(line=None, cut=500, height=1000, noise=True):
    """Two unlike scenes meeting at row `cut`, with an optional white line of `line` rows."""
    rng = np.random.default_rng(1)
    px = np.zeros((height, 1200, 3), dtype=np.uint8)
    px[:cut], px[cut:] = (70, 60, 50), (170, 140, 90)
    if noise:
        px = np.clip(px + rng.integers(-8, 8, px.shape), 0, 255).astype(np.uint8)
    if line:
        px[cut - line // 2:cut + line // 2] = 255
    out = io.BytesIO()
    Image.fromarray(px).save(out, format="PNG")
    return out.getvalue()


class TestFormatDefinition:
    def test_generate_asset_source_l2_l4_layers(self):
        assert FORMAT.asset_source == "generate"
        assert FORMAT.layers_used == "L2-L4"
        assert FORMAT.requires == []


class TestPrompt:
    def test_both_scenes_are_asked_for_as_one_person(self):
        """Live-reported 2026-12-10: a man had the problem and a woman got the solution."""
        text = prompt()
        assert "THE SAME PERSON is in both photographs: a woman trader of about 35 in a blue ankara top" in text
        assert "losing customers to network downtime" in text and "serving customers without interruption" in text
        assert "a roadside food stand" in text

    def test_rejects_a_setting_outside_the_controlled_vocabulary(self):
        with pytest.raises(InvalidSlotValue):
            prompt(nigerian_setting="Lekki, Lagos")

    def test_seasonal_context_is_optional_and_checked(self):
        assert "Detty December" not in prompt()
        assert "Detty December" in prompt(seasonal_context="Detty December")
        with pytest.raises(InvalidSlotValue):
            prompt(seasonal_context="Black Friday")


class TestSplitPanels:
    @pytest.mark.parametrize("kw", [{"line": 6}, {"line": 10, "cut": 455}, {"cut": 530}])
    def test_cuts_on_the_line_wherever_the_model_drew_it(self, kw):
        top, bottom = (np.asarray(Image.open(io.BytesIO(b)).convert("RGB")).astype(int)
                       for b in split_panels(picture(**kw), photo_area()))
        assert top.shape[:2] == bottom.shape[:2] == (472, 1080)
        # No sliver of the line or of the other scene at any edge.
        assert abs(top[-1].mean() - top[0].mean()) < 6 and abs(bottom[0].mean() - bottom[-1].mean()) < 6
        assert top.mean() < 90 < bottom.mean()

    def test_a_single_scene_is_refused(self):
        with pytest.raises(PanelsNotFound):
            split_panels(picture(cut=0), photo_area())


class TestBuildDocument:
    def test_the_scenes_fill_everything_above_the_button_strip(self):
        d = doc()
        bgs = sorted((l for l in d["layers"] if l["type"] == "ai_generated_background"), key=lambda l: l["y"])
        assert [b["url"] for b in bgs] == [PROBLEM_URL, SOLUTION_URL]
        assert bgs[0]["y"] == 0 and bgs[1]["y"] == bgs[0]["height"]
        assert bgs[1]["y"] + bgs[1]["height"] == d["canvas"]["height"] - cta_footer.HEIGHT

    def test_each_scene_has_a_brand_colour_band_behind_its_text(self):
        panel_color, _ = bold_panel_colors(PLACEHOLDER_TOKENS)
        bands = sorted((l for l in doc()["layers"] if str(l.get("fill_color", "")) == panel_color + "E6"),
                       key=lambda l: l["y"])
        assert len(bands) == 2
        assert bands[0]["y"] == 0
        assert bands[1]["y"] + bands[1]["height"] == photo_area()[1]

    def test_the_button_and_website_are_on_the_ad(self):
        text = [l["content"] for l in doc()["layers"] if l["type"] == "text"]
        assert "Learn More" in text and "urisocial.com" in text

    def test_logo_sits_on_the_strip_on_the_side_the_brand_chose(self):
        left = next(l for l in doc(brand_logo_url=LOGO_URL)["layers"] if l["type"] == "brand_asset")
        right = next(l for l in doc(brand_logo_url=LOGO_URL, logo_position="top_right", logo_size="large")["layers"]
                     if l["type"] == "brand_asset")
        assert left["x"] < 540 < right["x"]
        assert right["height"] > left["height"]
        assert left["y"] > photo_area()[1]

    def test_a_white_logo_gets_a_dark_strip(self):
        strip = next(l for l in doc(brand_logo_url=LOGO_URL, logo_is_light=True)["layers"]
                     if l.get("y") == photo_area()[1] and l["type"] == "shape")
        assert strip["fill_color"] == bold_panel_colors(PLACEHOLDER_TOKENS)[0]

    @pytest.mark.parametrize("kw", [{}, {"brand_logo_url": LOGO_URL}, {"brand_logo_url": LOGO_URL, "logo_is_light": True},
                                    {"brand_logo_url": LOGO_URL, "logo_position": "bottom_right"}])
    def test_passes_the_legibility_check(self, kw):
        assert check_legibility(doc(**kw), PLACEHOLDER_TOKENS) == []

    def test_text_too_long_for_its_band_is_refused(self):
        with pytest.raises(TextOverflowsScrim):
            doc(problem_text="network downtime is costing every single trader in this market real sales " * 2)
