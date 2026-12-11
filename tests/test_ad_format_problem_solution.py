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
    TextOverflowsBand,
    build_document,
    layout,
    panels_prompt,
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
                       for b in split_panels(picture(**kw), (1080, 640)))
        assert top.shape[:2] == bottom.shape[:2] == (320, 1080)
        # No sliver of the line or of the other scene at any edge.
        assert abs(top[-1].mean() - top[0].mean()) < 6 and abs(bottom[0].mean() - bottom[-1].mean()) < 6
        assert top.mean() < 90 < bottom.mean()

    def test_a_single_scene_is_refused(self):
        with pytest.raises(PanelsNotFound):
            split_panels(picture(cut=0), (1080, 640))


class TestBuildDocument:
    @pytest.mark.parametrize("problem", ["Messages pile up", "Late replies send your customers elsewhere"])
    def test_nothing_ever_lies_over_the_people(self, problem):
        """Seen on staging 2026-12-10: a two-line headline covered the woman's face."""
        d = doc(problem_text=problem)
        scenes = [l for l in d["layers"] if l["type"] == "ai_generated_background"]
        assert [s["url"] for s in scenes] == [PROBLEM_URL, SOLUTION_URL]
        assert sum(s["height"] for s in scenes) == layout(problem, "Stay online, keep every sale")["photos"][1]
        for layer in d["layers"]:
            if layer["type"] in ("shape", "text"):
                y0, y1 = layer["y"], layer["y"] + layer.get("height", 0)
                assert all(y1 <= s["y"] or y0 >= s["y"] + s["height"] for s in scenes), layer

    def test_bands_and_scenes_leave_no_gap(self):
        parts = sorted((l["y"], l["height"]) for l in doc()["layers"]
                       if l["type"] in ("shape", "ai_generated_background") and l["width"] == 1080)
        assert parts[0][0] == 0
        assert all(a[0] + a[1] == b[0] for a, b in zip(parts, parts[1:]))
        assert parts[-1][0] + parts[-1][1] == 1080

    def test_the_button_and_website_are_on_the_ad(self):
        text = [l["content"] for l in doc()["layers"] if l["type"] == "text"]
        assert "Learn More" in text and "urisocial.com" in text

    @pytest.mark.parametrize("position", ["top_left", "top_right", "bottom_left", "bottom_right"])
    def test_the_logo_is_where_the_brand_chose_and_off_the_people(self, position):
        logo = cta_footer.logo_layer(LOGO_URL, position, "large", 32, 1080)
        d = doc(**{"top_logo" if position.startswith("top") else "row_logo": logo})
        assert check_legibility(d, PLACEHOLDER_TOKENS) == []
        mark = next(l for l in d["layers"] if l["type"] == "brand_asset")
        assert (mark["x"] < 540) == position.endswith("left") and (mark["y"] < 540) == position.startswith("top")
        for scene in (l for l in d["layers"] if l["type"] == "ai_generated_background"):
            assert mark["y"] + mark["height"] <= scene["y"] or mark["y"] >= scene["y"] + scene["height"]
        if position.startswith("top"):
            assert mark["y"] + mark["height"] < min(l["y"] - l["font_size"] / 2 for l in d["layers"] if l["type"] == "text")

    def test_the_solution_panel_carries_on_behind_the_button(self):
        panels = [l for l in doc()["layers"] if l["type"] == "shape" and l["width"] == 1080]
        assert {p["fill_color"] for p in panels if p["y"] + p["height"] > 900} == {
            bold_panel_colors(PLACEHOLDER_TOKENS)[0]}

    def test_text_too_long_for_its_band_is_refused(self):
        with pytest.raises(TextOverflowsBand):
            doc(problem_text="network downtime is costing every single trader in this market real sales " * 2)
