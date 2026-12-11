"""
Text-Only — VSG-01-PROMPTS v2 §6.14.

"No image at all. Cheapest asset in the library, always legible under
compression, and the only format available to a business with zero
photographs." One line of `ink` on a `surface` field, occupying the middle
half of the canvas; an optional short second line in `ink-quiet`; a
price/action line in `accent` near the base. Nothing else in frame.

Asset source: `drawn` (L4 only) — no generation prompt, matching Us vs
Them/Receipt/Borrowed Interface.

Hard checks (§6.14): the headline must carry real information — a price, a
delivery area, a specific offer, a real fact — never sentiment alone;
abstraction fails harder here than anywhere else in the library because
there is nothing else on the canvas to carry the ad. Mechanically enforced
via the same §1.6 legibility floor every format in this package already
uses (minimum size, 7:1 contrast) — the "carries real information" rule
itself is a caller-side guarantee, not something derivable from a string.
"""
from typing import Dict, Optional, Tuple

from ._text_metrics import wrap_text
from .legibility import assert_legible
from .tokens import AdFormatDef, PLACEHOLDER_TOKENS, logo_badge_layers


class ContentOverflowsCanvas(ValueError):
    """assert_legible/check_legibility never validate content height against
    the canvas at all (confirmed reading legibility.py directly — it only
    checks font size/weight/contrast/hairline-stroke per layer) — so an
    unusually long headline (this format's own requirement is only that it
    carry "the one real fact," with no length cap on what that fact's
    actual sentence looks like) stacked with a subline and action
    line could in principle wrap to more lines than the canvas has room
    for. Raised instead of silently letting the block run off the frame or
    collide with the logo badge, same philosophy as this library's other
    overflow guards (borrowed_interface.ExchangeOverflowsCanvas,
    receipt.ReceiptOverflowsCanvas)."""
    pass

FORMAT = AdFormatDef(
    format_id="SEED-097",
    name="Text-Only",
    asset_source="drawn",
    layers_used="L4",
    brand_mark="required",  # VSG-01-PROMPTS v2 §6.14/§7
    requires=[],  # a drawn format needs no photo of anything
)

# §1.6's own floor is 42px; §6.14 states a stricter 72px minimum specifically
# for this format ("highest legibility burden in the library") since there's
# no image to carry any of the weight if the type fails.
_FONT_HEADLINE = 80
_FONT_SUBLINE = 38
_FONT_ACTION = 56
_PADDING = 88
_CARD_MARGIN = 40  # the card stands clear of the canvas edges


def _evenly(headline: str, max_width: int) -> list:
    """The headline on as few lines as it needs, broken so no word is left alone on the last one."""
    lines = wrap_text(headline, max_width, _FONT_HEADLINE, 700)
    narrow = max_width
    while len(lines) > 1 and narrow > max_width * 0.5:
        narrow -= 20
        tighter = wrap_text(headline, narrow, _FONT_HEADLINE, 700)
        if len(tighter) != len(lines):
            break
        lines = tighter
    return lines


def build_document(
    headline: str,
    subline: Optional[str] = None,
    action_line: Optional[str] = None,
    brand_logo_url: str = None,
    canvas_size: Tuple[int, int] = (1080, 1080),
    tokens: Dict[str, str] = None,
    background_url: Optional[str] = None,
) -> Dict:
    """
    headline: the one real fact this ad exists to say — a price, a delivery
    area, a specific offer. Rendered centred in the middle half of the
    canvas (§6.14's own composition instruction), never the full height, so
    it reads as a considered statement rather than a filled-in placeholder.
    subline / action_line: optional supporting line and closing price/action
    — both genuinely optional per §6.14; omitting either is a normal,
    correct use of this format, not a partial one.

    background_url: an optional AI-generated backdrop (see vsg01_orchestrator's
    _build_text_only). Unlike Receipt, this format has no enclosing card —
    text sits directly on the canvas — so a solid `field`-coloured card is
    added behind the text block whenever a background is present, satisfying
    §1.6's "text over photography requires a solid field plate" rule.
    Omitted (None) keeps the original flat `surface` background with no
    card, exactly as before.
    """
    t = tokens or PLACEHOLDER_TOKENS
    width, height = canvas_size
    max_text_width = width - 2 * _PADDING

    headline_lines = _evenly(headline, max_text_width)
    subline_lines = wrap_text(subline, max_text_width, _FONT_SUBLINE) if subline else []
    action_lines = wrap_text(action_line, max_text_width, _FONT_ACTION, 700) if action_line else []

    headline_line_h = int(_FONT_HEADLINE * 1.25)
    subline_line_h = int(_FONT_SUBLINE * 1.3)
    action_line_h = int(_FONT_ACTION * 1.3)

    # A short brand-accent rule above the headline — the one piece of visual
    # identity this otherwise bare format carries besides the logo badge.
    # Kept small and centred so it reads as a considered mark, not decoration.
    _RULE_H = 8
    _RULE_W = 96
    _RULE_GAP = 40

    block_height = (
        _RULE_H + _RULE_GAP
        + len(headline_lines) * headline_line_h
        + (24 + len(subline_lines) * subline_line_h if subline_lines else 0)
        + (48 + len(action_lines) * action_line_h if action_lines else 0)
    )
    outer_margin = 72
    if block_height > height - 2 * outer_margin:
        raise ContentOverflowsCanvas(
            f"content block needs {block_height}px, taller than the available "
            f"{height - 2 * outer_margin}px — shorten the headline/subline/action_line"
        )
    block_top = (height - block_height) // 2

    layers = []
    z = 0

    if background_url:
        z += 1
        layers.append({
            "type": "ai_generated_background", "z_index": z,
            "url": background_url, "x": 0, "y": 0, "width": width, "height": height,
        })
        card_pad = 64
        z += 1
        layers.append({
            "type": "shape", "z_index": z, "shape": "rounded_rect",
            "x": _CARD_MARGIN, "y": block_top - card_pad,
            "width": width - 2 * _CARD_MARGIN,
            "height": block_height + 2 * card_pad,
            "corner_radius": 24, "fill_color": t["field"],
        })

    z += 1
    layers.append({
        "type": "shape", "z_index": z, "shape": "rounded_rect",
        "x": (width - _RULE_W) // 2, "y": block_top,
        "width": _RULE_W, "height": _RULE_H, "corner_radius": _RULE_H // 2,
        "fill_color": t["accent"],
    })

    y = block_top + _RULE_H + _RULE_GAP
    z += 1
    layers.append({
        "type": "text", "z_index": z, "content": "\n".join(headline_lines),
        "x": width // 2, "y": y, "font_size": _FONT_HEADLINE, "font_weight": 700, "color": t["ink"],
        "text_align": "ma", "line_align": "center",
    })
    y += len(headline_lines) * headline_line_h

    if subline_lines:
        y += 24
        z += 1
        layers.append({
            "type": "text", "z_index": z, "content": "\n".join(subline_lines),
            "x": width // 2, "y": y, "font_size": _FONT_SUBLINE, "color": t["ink-quiet"], "secondary": True,
            "text_align": "ma", "line_align": "center",
        })
        y += len(subline_lines) * subline_line_h

    if action_lines:
        y += 48
        z += 1
        layers.append({
            "type": "text", "z_index": z, "content": "\n".join(action_lines),
            "x": width // 2, "y": y, "font_size": _FONT_ACTION, "font_weight": 700, "color": t["accent"],
            "text_align": "ma", "line_align": "center",
        })

    badge_layers, z = logo_badge_layers(brand_logo_url, width, height, z)
    layers.extend(badge_layers)

    document = {
        "canvas": {"width": width, "height": height, "background_color": t["surface"]},
        "layers": layers,
    }
    assert_legible(document, t)
    return document


async def render(*args, **kwargs) -> bytes:
    """Build + render in one call — the only entry point most callers need."""
    from app.agents.social_media_manager.services.document_renderer_service import DocumentRendererService
    document = build_document(*args, **kwargs)
    return await DocumentRendererService.render_to_png(document)
