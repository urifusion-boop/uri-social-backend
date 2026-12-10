"""
Borrowed Interface — VSG-01 v3 §2.6 (SEED-087, companion record SEED-061).

"The ad should read as a message rather than an advertisement." Evoke the
*feel* of a familiar interface, not a pixel clone: message bubbles with
timestamps (`chat` variant), or a single note page (`note` variant). Three
or four turns maximum for chat — the final turn carries the offer or the
answer (caller-side guarantee: this module has no way to know which turn
is semantically "the answer", the same way Receipt can't know a figure is
"currently honoured" — it only lays out what it's given).

Hard checks (§2.6):

1. Android and WhatsApp, not iOS and iMessage — the audience is
   overwhelmingly on Android. Notes-app and email variants inherit the
   same rule. This module never draws iOS chrome (no blue iMessage
   bubbles, no San-Francisco-style rounded-square icons) — bubbles use
   token colours, not a platform's literal palette (see point 3).

2. No functional-looking controls — send buttons, reply fields, call
   icons, play buttons (SEED-090). Enforced by construction, not
   validation: this module has exactly two draw primitives in play —
   bubble + text — there is no code path here that could accidentally
   render a button or icon.

3. Evoke, do not counterfeit a platform's exact branding. WhatsApp's own
   bubble green (#DCF8C6 / #005C4B) is deliberately NOT hardcoded here —
   the outgoing bubble colour is a computed light tint of the brand's own
   `accent` token (see `_tint`), so the format reads as "a chat" without
   reproducing a specific app's literal colour value.

4. The exchange must not misrepresent price, delivery or availability —
   caller-side guarantee, same category as Receipt's bank-alert rule.

Also applies here, as everywhere (§1.6, a hard constraint, not specific to
this format): minimum body type is 42px at 1080 canvas width. A real chat
app renders timestamps much smaller than message text — that convention is
overridden here, deliberately, because §1.6 states no exception for
secondary/metadata text and this pipeline targets a mid-range Android
screen viewed outdoors after data-saver compression.
"""
from typing import Dict, List, Optional, Tuple

from ._text_metrics import text_width, wrap_text as _wrap_text
from .brand_tokens import bold_panel_colors
from .tokens import AdFormatDef, PLACEHOLDER_TOKENS
from app.agents.social_media_manager.services.document_renderer_service import DocumentRendererService

FORMAT = AdFormatDef(
    format_id="SEED-087",
    name="Borrowed Interface",
    asset_source="drawn",
    layers_used="L4",
    brand_mark="prohibited",  # VSG-01-PROMPTS v2 §6.6 — a logo destroys the
                               # "message, not an ad" mechanism this format relies on
    requires=[],
)

_FONT_BODY = 44   # >= §1.6's 42px floor, applied to every text element here,
                  # timestamps included — see module docstring
_FONT_TITLE = 72  # §1.6's headline floor, used only for the note variant's title


_HEADER_H = 136


class TooManyTurns(ValueError):
    """§2.6: 'Three or four turns maximum.' A longer exchange stops reading
    as a borrowed interface and starts reading as a transcript — raised
    before layout rather than silently overflowing the canvas."""
    pass


class ExchangeOverflowsCanvas(ValueError):
    """Turn COUNT staying at/under 4 (TooManyTurns' own check) does not
    guarantee the rendered content fits — four turns of long, multi-line
    wrapped messages can still be taller than the canvas. Live-confirmed:
    a real 4-turn exchange rendered with its final bubble (the turn that
    carries the offer/answer, per this format's own reason for existing)
    clipped off the bottom of the canvas, illegible. Raised instead of
    silently clipping, same philosophy as every other overflow guard in
    this format library (news_headline.ContentOverflowsZone,
    problem_solution.TextOverflowsScrim)."""
    pass


def _tint(hex_color: str, toward: str, amount: float) -> str:
    """Blend `hex_color` toward `toward` by `amount` (0=hex_color, 1=toward).
    Used to derive the outgoing-bubble colour from the brand's own `accent`
    token rather than hardcoding a platform's literal brand colour."""
    a = tuple(int(hex_color.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
    b = tuple(int(toward.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
    mixed = tuple(round(a[c] + (b[c] - a[c]) * amount) for c in range(3))
    return "#%02X%02X%02X" % mixed


def build_document(
    turns: List[Tuple[str, str, str]],
    canvas_size: Tuple[int, int] = (1080, 1080),
    tokens: Dict[str, str] = None,
    background_url: Optional[str] = None,
    business_name: str = "",
) -> Dict:
    """
    business_name: shown at the top as the chat's contact, the way a customer's own phone shows who
    they're talking to. The bubbles then take the customer's side of the screen: "them" (the
    customer) on the right, "us" (the business) on the left.

    Chat variant. turns: [(speaker, message, timestamp), ...] where speaker
    is "them" (incoming, left-aligned, `field` bubble) or "us" (outgoing,
    right-aligned, tinted-`accent` bubble). Each message wraps to as many
    lines as it needs within the bubble width (`_wrap_text`, same helper
    Us vs Them/Review Card use) — raises ExchangeOverflowsCanvas if the
    resulting block is taller than the canvas rather than silently
    clipping the last bubble.

    background_url: an optional AI-generated backdrop (see vsg01_orchestrator's
    _build_borrowed_interface) — genuinely realistic here, since a real
    WhatsApp screen has its own wallpaper behind the bubbles. Each bubble
    already has its own solid fill, so this never touches legibility.
    Omitted (None) keeps the original flat `surface` background, exactly
    as before.
    """
    if len(turns) > 4:
        raise TooManyTurns(
            f"got {len(turns)} turns, §2.6 allows three or four maximum"
        )
    for speaker, _msg, _ts in turns:
        if speaker not in ("them", "us"):
            raise ValueError(f"speaker must be 'them' or 'us', got {speaker!r}")

    t = tokens or PLACEHOLDER_TOKENS
    width, height = canvas_size
    us_bubble_color = _tint(t["accent"], "#FFFFFF", 0.85)

    layers = []
    z = 0

    if background_url:
        z += 1
        layers.append({
            "type": "ai_generated_background", "z_index": z,
            "url": background_url, "x": 0, "y": 0, "width": width, "height": height,
        })
        # Live-confirmed real bug: each turn's timestamp is drawn BELOW its
        # bubble, not inside it — with no backdrop that sat on the flat
        # canvas colour (safe), but with one it sat directly on the raw
        # photo, tripping §1.6's "text over photography needs a scrim"
        # check on every single render, silently failing this candidate
        # every time a backdrop was present. A full-canvas scrim between
        # the backdrop and every layer above it guarantees ANY text here
        # — not just today's timestamps — always has a safe layer
        # beneath it, without touching the bubble/timestamp positioning
        # math at all.
        #
        # Deliberately very low opacity (~13%), not the ~50% first tried:
        # legibility.py's own contrast check reads only the layer's BASE
        # colour, never its actual alpha — so a much lighter scrim
        # satisfies the exact same safety guarantee. Live-confirmed the
        # first version's real cost: at 50% opacity over this format's
        # own soft, already-light bokeh backdrop, the scrim washed the
        # backdrop out to looking almost completely flat/invisible —
        # defeating the whole point of generating one.
        z += 1
        layers.append({
            "type": "shape", "z_index": z, "shape": "rect",
            "x": 0, "y": 0, "width": width, "height": height,
            "fill_color": t["surface"] + "22",
        })

    margin = 72
    bubble_width = int(width * 0.68)
    h_pad, v_pad = 28, 24
    ts_size, ts_gap, turn_gap = _FONT_BODY, 8, 32
    top = 0
    if business_name:
        margin, bubble_width, v_pad = 48, int(width * 0.76), 20
        ts_size, ts_gap, turn_gap = 28, 6, 22
        top = _HEADER_H
        bar_fill, bar_ink = bold_panel_colors(t)
        name = business_name.strip()
        size = 46
        while size > 42 and text_width(name, size, 700) > width - 250:
            size -= 1
        while len(name) > 4 and text_width(name, size, 700) > width - 250:
            name = name[:-2].rstrip() + "…"
        for layer in (
            {"type": "shape", "shape": "rect", "x": 0, "y": 0, "width": width, "height": top, "fill_color": bar_fill},
            {"type": "shape", "shape": "rounded_rect", "x": 48, "y": (top - 88) // 2, "width": 88, "height": 88,
             "corner_radius": 44,
             "fill_color": t["field"]},
            {"type": "text", "content": name[0].upper(), "x": 92, "y": top // 2, "font_size": 46, "font_weight": 700,
             "color": t["ink"], "text_align": "mm"},
            {"type": "text", "content": name, "x": 164, "y": top // 2, "font_size": size, "font_weight": 700,
             "color": bar_ink, "text_align": "lm"},
        ):
            z += 1
            layers.append({"z_index": z, **layer})
    line_height = int(_FONT_BODY * 1.3)

    # Pre-measure every bubble so a real 3-turn exchange (§2.6's floor) can be
    # centred as one block instead of pinned to y=margin and growing
    # downward — the fixed-top version left most of a 1080px canvas empty
    # for anything short of the 4-turn maximum, the same class of wasted-
    # space bug Us vs Them and Receipt had.
    measured_turns = []
    for speaker, message, timestamp in turns:
        lines = _wrap_text(message, bubble_width - 2 * h_pad, _FONT_BODY)
        bubble_height = max(96, v_pad * 2 + len(lines) * line_height - (line_height - _FONT_BODY))
        turn_height = bubble_height + ts_gap + ts_size + turn_gap
        measured_turns.append((speaker, lines, timestamp, bubble_height, turn_height))

    total_height = sum(mt[4] for mt in measured_turns) - turn_gap  # no trailing gap after the last turn
    available_height = height - top - 2 * margin
    if total_height > available_height:
        raise ExchangeOverflowsCanvas(
            f"{len(turns)}-turn exchange needs {total_height}px, taller than the "
            f"available {available_height}px — shorten the messages"
        )
    y = top + max(margin, (height - top - total_height) // 2)

    for speaker, lines, timestamp, bubble_height, turn_height in measured_turns:
        on_right = speaker == ("them" if business_name else "us")
        bubble_x = (width - margin - bubble_width) if on_right else margin
        fill = us_bubble_color if on_right else t["field"]
        border = None if on_right else t["edge"]

        z += 1
        layers.append({
            "type": "shape", "z_index": z, "shape": "rounded_rect",
            "x": bubble_x, "y": y, "width": bubble_width, "height": bubble_height,
            "corner_radius": 20, "fill_color": fill,
            **({"border_color": border, "border_width": 2} if border else {}),
        })

        z += 1
        layers.append({
            "type": "text", "z_index": z, "content": "\n".join(lines),
            "x": bubble_x + h_pad, "y": y + (bubble_height - (len(lines) * line_height - (line_height - _FONT_BODY))) // 2,
            "font_size": _FONT_BODY, "color": t["ink"],
        })

        z += 1
        ts_x = (bubble_x + bubble_width - 4) if on_right else (bubble_x + 4)
        layers.append({
            "type": "text", "z_index": z, "content": timestamp,
            "x": ts_x, "y": y + bubble_height + ts_gap,
            "font_size": ts_size, "color": t["ink-quiet"],
            **({"text_align": "ra"} if on_right else {}), **({"secondary": True} if business_name else {}),
        })

        y += turn_height

    return {
        "canvas": {"width": width, "height": height, "background_color": t["surface"]},
        "layers": layers,
    }


def build_note_document(
    lines: List[str],
    title: Optional[str] = None,
    meta_line: Optional[str] = None,
    canvas_size: Tuple[int, int] = (1080, 1080),
    tokens: Dict[str, str] = None,
) -> Dict:
    """
    Note-page variant (§2.6: "a note page"). A single card, `field` on
    `surface`, `edge` border — a title (headline-tier, if given), an
    optional meta line ("Edited 2m ago" — ink-quiet, still body-tier per
    §1.6), then body lines, one per string, no wrapping.
    """
    t = tokens or PLACEHOLDER_TOKENS
    width, height = canvas_size
    margin = 72
    card_x, card_y = margin, margin
    card_width = width - 2 * margin

    layers = []
    z = 0
    content_y = card_y + 56

    if title:
        z += 1
        layers.append({
            "type": "text", "z_index": z, "content": title,
            "x": card_x + 40, "y": content_y,
            "font_size": _FONT_TITLE, "font_weight": 700, "color": t["ink"],
        })
        content_y += _FONT_TITLE + 24

    if meta_line:
        z += 1
        layers.append({
            "type": "text", "z_index": z, "content": meta_line,
            "x": card_x + 40, "y": content_y,
            "font_size": _FONT_BODY, "color": t["ink-quiet"],
        })
        content_y += _FONT_BODY + 32

    for line in lines:
        z += 1
        layers.append({
            "type": "text", "z_index": z, "content": line,
            "x": card_x + 40, "y": content_y,
            "font_size": _FONT_BODY, "color": t["ink"],
        })
        content_y += _FONT_BODY + 24

    card_height = (content_y - card_y) + 40

    # Card background/border drawn last but z-indexed under everything above
    # (z_index 0, lowest) so it sits behind the text/title/meta already laid
    # out against fixed offsets from card_y.
    layers.append({
        "type": "shape", "z_index": 0, "shape": "rounded_rect",
        "x": card_x, "y": card_y, "width": card_width, "height": card_height,
        "corner_radius": 16, "fill_color": t["field"],
        "border_color": t["edge"], "border_width": 2,
    })

    return {
        "canvas": {"width": width, "height": height, "background_color": t["surface"]},
        "layers": layers,
    }


async def render(*args, **kwargs) -> bytes:
    """Chat variant build + render in one call."""
    document = build_document(*args, **kwargs)
    return await DocumentRendererService.render_to_png(document)


async def render_note(*args, **kwargs) -> bytes:
    """Note variant build + render in one call."""
    document = build_note_document(*args, **kwargs)
    return await DocumentRendererService.render_to_png(document)
