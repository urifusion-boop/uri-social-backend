"""
Problem / Solution — VSG-01 v3 §2.3 (SEED-080).

"Default choice when nothing more specific fits. Lowest policy risk in the
library." Two zones, fixed order: problem (top), solution (bottom) — a
naira-cost problem stated concretely, a solution stated as outcome, not
feature. One focal point per zone, roughly 15 words total between them.

Asset source: `generate` — permitted here specifically because the image
illustrates a SITUATION, not the product (§1.2's product-truthfulness rule
still applies: if the solution zone needs to show the actual product, that
half is upload_as_is instead, not generated — out of scope for this
module, which only ever generates).

Both scenes are drawn by ONE image call, stacked in one picture, then cut
apart (split_panels). They used to be two separate calls, and each invented
its own person: a man had the problem and a woman got the solution
(live-reported 2026-12-10). One picture keeps the same person, clothes and
place in both, with no extra wait.

The text bands have their own space and the scenes are drawn to fit exactly
what is left between them (layout). The bands used to lie over the photos,
in an area the prompt asked to be left empty; when the model put a head
there, a two-line headline covered the face (seen on staging, 2026-12-10).

Hard checks (§2.3):

1. "The pain named must be one the seller can actually resolve." Caller-
   side guarantee, same category as Receipt's "every figure real and
   honoured" — this module has no way to judge whether a stated problem is
   one a given business can actually fix.

2. "Text-led, so §1.6 applies harder than anywhere else." Enforced, not
   just noted: build_document calls legibility.assert_legible() on its own
   output before returning — the only format module in this library that
   self-checks rather than leaving it to an external caller, because §2.3
   itself singles this format out for a harder bar than the rest.
"""
import io
from typing import Dict, Optional, Tuple

from ..visual_slots import resolve_nigerian_setting
from ..layer2_generation import REPRESENTATION_BLOCK, seasonal_context_clause
from . import cta_footer
from ._type import balance_two, fit_headline
from .brand_tokens import bold_panel_colors
from .legibility import assert_legible
from .tokens import AdFormatDef, PLACEHOLDER_TOKENS

FORMAT = AdFormatDef(
    format_id="SEED-080",
    name="Problem / Solution",
    asset_source="generate",
    layers_used="L2-L4",
    brand_mark="optional",  # VSG-01-PROMPTS v2 §6.3
    requires=[],  # `generate` needs no photo from the business at all
)

DEFAULT_FONT = "Poppins"
_FONT_COPY = 56  # text-led format — well above the §1.6 floor, not just at it
_FONT_SMALLEST = 46
_MAX_LINES = 2
_ZONE_TEXT_PADDING = 48
_LINE_PITCH = 1.22
_LOGO_GAP = 22
_ROOM = cta_footer.ROOM["button"] + 10


class TextOverflowsBand(ValueError):
    """§2.3: 'Text-led, so §1.6 applies harder than anywhere else.' Copy that can't fit its band at a
    readable size is refused rather than spilling out of it."""


def _fit_band_text(text: str, zone_name: str, family: str, width: int) -> Tuple[int, list]:
    try:
        size, lines = fit_headline(
            text, family, 700, width - 2 * _ZONE_TEXT_PADDING, _MAX_LINES, _FONT_COPY, _FONT_SMALLEST)
        return size, balance_two(lines, family, size, 700)
    except ValueError as e:
        raise TextOverflowsBand(f"{zone_name} text: {e} (§2.3: roughly 15 words total)") from e


def layout(
    problem_text: str, solution_text: str, headline_font: str = DEFAULT_FONT,
    canvas_size: Tuple[int, int] = (1080, 1080), logo_height: int = 0,
) -> Dict:
    """logo_height: room kept above the first headline for a logo at the top of the ad.
    Where everything goes, worked out from the words before any picture is drawn:
    {"problem"/"solution": (size, lines, band height), "photos": (width, height of both scenes)}."""
    width, height = canvas_size
    out, bands = {}, 0
    for name, text in (("problem", problem_text), ("solution", solution_text)):
        size, lines = _fit_band_text(text, name, headline_font, width)
        band = len(lines) * int(size * _LINE_PITCH) + _ZONE_TEXT_PADDING
        if logo_height and name == "problem":
            band += logo_height + _LOGO_GAP
        out[name] = (size, lines, band)
        bands += band
    out["photos"] = (width, (height - _ROOM - bands) // 2 * 2)
    return out


class PanelsNotFound(ValueError):
    """The picture didn't come back as two stacked scenes with a clear line between them."""


def panels_prompt(
    character: str, problem_situation: str, solution_situation: str, nigerian_setting: str,
    seasonal_context: Optional[str] = None,
) -> str:
    """Both scenes in one picture. VSG-01-PROMPTS v3 §6.3's direction for each half is kept: muted and
    overcast for the problem, brighter and warmer for the solution, real and professionally shot, with
    REPRESENTATION_BLOCK (§1.7) stated because models lighten skin under bright daylight."""
    seasonal = seasonal_context_clause(seasonal_context)
    return (
        "Create ONE picture made of exactly two wide photographs stacked one above the other, like a "
        "before-and-after. The top photograph fills exactly the top half and the bottom photograph fills "
        "exactly the bottom half. Between them is one straight, thin, pure white horizontal line running "
        "edge to edge exactly halfway down. No other borders, frames or gaps. "
        f"THE SAME PERSON is in both photographs: {character}. Same face, same hairstyle, same age and "
        "build, same clothes, in the same place, clearly recognisable as one individual a little later. "
        "Never a different person. "
        f"Both are professionally shot, real Nigerian photographs set in {resolve_nigerian_setting(nigerian_setting)}, "
        "with specific, believable environmental detail, never a generic or empty backdrop. "
        f"{REPRESENTATION_BLOCK}. "
        f"TOP photograph, the problem: {problem_situation}. A genuine, unguarded expression of frustration "
        "or difficulty, with the relevant object in sharp detail. Muted, slightly desaturated natural "
        "colours, overcast or shaded daylight. The person's face and upper body are clearly visible in the "
        "middle of this photograph, with the whole head inside it and clear space above the hair. "
        f"BOTTOM photograph, the same person after it is solved: {solution_situation}. The same place, now "
        "visibly tidier, and a genuine expression of relief or quiet satisfaction. Brighter natural daylight, "
        "warmer but realistic tones. The person's face and upper body are clearly visible in the middle "
        "of this photograph, with the whole head inside it and clear space above the hair. Same camera "
        "distance in both, so they read as one story. "
        f"Real and unposed, not amateur.{(' ' + seasonal) if seasonal else ''}"
    )


def split_panels(image_bytes: bytes, size: Tuple[int, int]) -> Tuple[bytes, bytes]:
    """Cut the two-scene picture along its dividing line into (problem, solution) WebP images, each
    half of `size`. The line is looked for around the middle, since the model doesn't draw it on the
    exact pixel. Raises PanelsNotFound when there is no edge-to-edge line to cut along."""
    import numpy as np
    from PIL import Image, ImageOps

    im = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    grey = np.asarray(im.convert("L"), dtype=float)
    height = grey.shape[0]
    lo, hi = int(height * 0.38), int(height * 0.62)
    white = (grey[lo:hi] > 225).mean(axis=1) > 0.96
    # How much of the width changes sharply from one row to the next: near 1 only at a real cut.
    jump = (np.abs(np.diff(grey[lo - 1:hi], axis=0)) > 18).mean(axis=1)
    if white.any():
        rows = np.flatnonzero(white)
        centre = height / 2 - lo
        seed = rows[np.argmin(np.abs(rows - centre))]
        first = last = int(seed)
        while first > 0 and white[first - 1]:
            first -= 1
        while last < len(white) - 1 and white[last + 1]:
            last += 1
        if last - first > height * 0.04:
            raise PanelsNotFound("a pale area, not a dividing line")
        top_end, bottom_start = lo + first, lo + last + 1
    elif jump.max() > 0.6:
        top_end = bottom_start = lo + int(jump.argmax())
    else:
        raise PanelsNotFound("no dividing line near the middle")
    trim = max(2, round(height * 0.004))  # the line's own soft edge
    out = []
    target = (size[0], size[1] // 2)
    for box, focus in (((0, 0, im.width, top_end - trim), 0.3), ((0, bottom_start + trim, im.width, height), 0.3)):
        buf = io.BytesIO()
        ImageOps.fit(im.crop(box), target, Image.Resampling.LANCZOS, centering=(0.5, focus)).save(
            buf, format="WEBP", quality=95)
        out.append(buf.getvalue())
    return out[0], out[1]


def build_document(
    problem_image_url: str,
    solution_image_url: str,
    problem_text: str,
    solution_text: str,
    button: Dict[str, str],
    business_name: str = "",
    canvas_size: Tuple[int, int] = (1080, 1080),
    tokens: Dict[str, str] = None,
    headline_font: str = DEFAULT_FONT,
    row_logo: Optional[Dict] = None,
    top_logo: Optional[Dict] = None,
) -> Dict:
    """
    problem_image_url / solution_image_url: the two halves of the one
    generated picture (split_panels), already hosted — this function only
    lays them out.
    problem_text / solution_text: the actual Layer 4 copy — a naira-cost
    problem, an outcome-stated solution (§2.3's caller-side guarantee, not
    enforced here — see module docstring's hard check 1).
    button: destination.ad_button() — see cta_footer.py.
    top_logo / row_logo: the brand's logo (cta_footer.logo_layer), above the first headline or beside the
    button, whichever the brand chose.
    """
    t = tokens or PLACEHOLDER_TOKENS
    plan = layout(problem_text, solution_text, headline_font, canvas_size, top_logo["height"] if top_logo else 0)
    width, photos_height = plan["photos"]
    scene_h = photos_height // 2
    panel_color, panel_text = bold_panel_colors(t)
    layers = []

    def band(name: str, y: int, height: int) -> None:
        size, lines, _ = plan[name]
        pitch = int(size * _LINE_PITCH)
        layers.append({"type": "shape", "shape": "rect", "x": 0, "y": y, "width": width,
                       "height": height, "fill_color": panel_color})
        first = y + height // 2 - pitch * (len(lines) - 1) // 2
        for i, line in enumerate(lines):
            layers.append({"type": "text", "content": line, "font_family": headline_font, "font_size": size,
                           "font_weight": 700, "color": panel_text, "x": _ZONE_TEXT_PADDING,
                           "y": first + i * pitch, "text_align": "lm"})

    top = plan["problem"][2]
    room = top_logo["height"] + _LOGO_GAP if top_logo else 0
    band("problem", room, top - room)
    if top_logo:
        layers[0].update(y=0, height=top)
        layers.append(dict(top_logo))
    for i, url in enumerate((problem_image_url, solution_image_url)):
        layers.append({"type": "ai_generated_background", "url": url,
                       "x": 0, "y": top + i * scene_h, "width": width, "height": scene_h})
    below = top + photos_height
    band("solution", below, canvas_size[1] - _ROOM - below)
    # The same panel goes on down behind the website and button.
    layers.append({"type": "shape", "shape": "rect", "x": 0, "y": canvas_size[1] - _ROOM,
                   "width": width, "height": _ROOM, "fill_color": panel_color})
    for z, layer in enumerate(layers, start=1):
        layer["z_index"] = z
    layers.extend(cta_footer.row_layers(
        button, business_name,
        cta_footer.Place(panel_color, _ZONE_TEXT_PADDING, width - _ZONE_TEXT_PADDING,
                         cta_footer.middle_of_row(canvas_size[1], "button")), t, "button", len(layers), row_logo))

    document = {
        "canvas": {"width": canvas_size[0], "height": canvas_size[1], "background_color": t["surface"]},
        "layers": layers,
    }
    assert_legible(document, t)
    return document
