"""
Humour / Cartoon — VSG-01 v3 §2.12 (SEED-089).

"The brand can carry it and the joke is about a shared situation." Single
panel, one idea, punchline in the image rather than the caption — the
humour is a visual sight gag the illustration itself carries.

The picture alone didn't work as an ad, though: an owner's cartoon came out
with no words, no name and no button, so nobody could tell what it was
selling (live-reported 2026-12-10). The cartoon now sits between one short
line that ties the joke to the business and the strip with the ad's button.
Neither is laid over the drawing, and §1.1 still holds: Layer 2 never
produces readable text. The logo itself stays out (brand_mark below); the
strip shows the website or the business's name instead.

Asset source: `generate` only (illustration, no product claim) — no
upload_as_is path exists for this format; there is no "real photo" of a
cartoon.

Hard checks (§2.12):

1. "The joke targets a situation, never a group. No ethnic, regional or
   religious stereotype — Nigeria has live fault lines on all three, and
   a templated joke propagating across hundreds of accounts turns one
   lapse into a book-wide incident." Left as a caller-side/retrieval-time
   judgement, same honest framing as Starter Pack's identical-shaped hard
   check: whether a joke "targets a situation" versus "targets a group"
   is a semantic judgement about framing, not something a keyword guard
   could do justice to — it would either miss real stereotyping or
   wrongly flag legitimate situational humour that happens to mention a
   place or culture.

2. HumanReviewRequired — "Needs human review before shipping on the ₦15k
   tier, where no operator sees the asset first." The one format in this
   entire library where §5's framing ("automated blocks, not review
   prompts... no human sees the asset before it ships") is explicitly
   overridden. Enforced structurally, same pattern as every permission-
   gated format in this library: human_reviewed has no default value, so
   a caller cannot silently skip the review this format specifically
   requires that no other one does.
"""
from typing import Dict, Tuple

from ..visual_slots import resolve_nigerian_setting
from . import cta_footer
from ._type import balance_two, fit_headline
from .brand_tokens import bold_panel_colors
from .legibility import assert_legible
from .tokens import AdFormatDef, PLACEHOLDER_TOKENS

FORMAT = AdFormatDef(
    format_id="SEED-089",
    name="Humour / Cartoon",
    asset_source="generate",
    layers_used="L2-L4",
    brand_mark="prohibited",  # VSG-01-PROMPTS v2 §6.12 — a logo kills a joke;
                               # attribution comes from Meta's Sponsored label
    requires=[],
)

DEFAULT_FONT = "Poppins"
_HEAD_H = 180
_PAD = 48


def art_size(canvas_size: Tuple[int, int] = (1080, 1080)) -> Tuple[int, int]:
    """The cartoon's own box, so it is drawn in that shape and nothing is cropped off the joke."""
    return canvas_size[0], canvas_size[1] - _HEAD_H


class HumanReviewRequired(ValueError):
    """§2.12: 'Needs human review before shipping on the ₦15k tier, where
    no operator sees the asset first.' A required, no-default parameter
    rather than an implicit yes — see module docstring."""
    pass


def build_document(
    illustration_url: str,
    headline: str,
    button: Dict[str, str],
    human_reviewed: bool,
    business_name: str = "",
    canvas_size: Tuple[int, int] = (1080, 1080),
    tokens: Dict[str, str] = None,
    headline_font: str = DEFAULT_FONT,
) -> Dict:
    """
    illustration_url: a real Layer 2 generated cartoon, art_size() in shape, carrying the joke itself.
    headline: the one short line above it. Raises ValueError if it can't fit two lines.
    button: destination.ad_button() — see cta_footer.py.
    human_reviewed: confirmation a human has reviewed this specific asset
    before it ships — required, see HumanReviewRequired above.
    """
    if not human_reviewed:
        raise HumanReviewRequired(
            "this format requires human review before shipping (§2.12) — "
            "pass human_reviewed=True only once that review has actually happened"
        )

    t = tokens or PLACEHOLDER_TOKENS
    width, height = canvas_size
    _, art_h = art_size(canvas_size)
    panel_color, panel_text = bold_panel_colors(t)
    size, lines = fit_headline(headline, headline_font, 700, width - 2 * _PAD, 2, 64, 46)
    lines = balance_two(lines, headline_font, size, 700)
    pitch = int(size * 1.18)
    first = _HEAD_H // 2 - pitch * (len(lines) - 1) // 2

    layers = [
        {"type": "ai_generated_background", "url": illustration_url,
         "x": 0, "y": _HEAD_H, "width": width, "height": art_h},
        {"type": "shape", "shape": "rect", "x": 0, "y": 0, "width": width, "height": _HEAD_H,
         "fill_color": panel_color},
    ]
    for i, line in enumerate(lines):
        layers.append({"type": "text", "content": line, "font_family": headline_font, "font_size": size,
                       "font_weight": 700, "color": panel_text, "x": _PAD, "y": first + i * pitch,
                       "text_align": "lm"})
    for z, layer in enumerate(layers, start=1):
        layer["z_index"] = z
    layers.extend(cta_footer.fade_layers(width, height, panel_color, 1))  # over the art only
    layers.extend(cta_footer.row_layers(
        button, business_name, cta_footer.Place(panel_color, _PAD, width - _PAD,
                                                cta_footer.middle_of_row(height, "button")), t, "button", len(layers)))

    document = {
        "canvas": {"width": width, "height": height, "background_color": t["surface"]},
        "layers": layers,
    }
    assert_legible(document, t)
    return document


def _illustration_prompt(situation: str, nigerian_setting: str) -> str:
    return (
        f"Single-panel cartoon illustration depicting {situation}, in "
        f"{resolve_nigerian_setting(nigerian_setting)}, humorous and lighthearted, "
        "clean confident linework with varied line weight, bold saturated flat "
        "colours, exaggerated expressive poses and faces that sell the joke at "
        "a glance, dynamic composition with a clear foreground/background "
        "read, one single clear visual punchline, polished professional comic "
        "illustration style. Fill the background with specific, recognisable "
        "environmental detail from the setting itself, not a flat empty "
        "colour field. Any "
        "human characters shown must have deep brown to dark brown skin and "
        "West African features, consistent with a Nigerian setting — never "
        "default to light-skinned or Western-coded characters. No real-world "
        "brand logos, uniforms, or liveries on any person or vehicle — "
        "generic, unbranded clothing and vehicles only. Faces, hands and the "
        "joke itself stay in the upper two thirds; the lowest quarter is only floor, "
        "ground or the front of a counter. Fill the frame edge "
        "to edge with the scene, no empty background padding."
    )
