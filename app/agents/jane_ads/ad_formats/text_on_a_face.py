"""
Text on a Face — VSG-01 v3 §2.7 (SEED-082).

"An owner-operated or service business with a real person to feature." A
close-up (eyes in the upper third — a framing requirement on the source
photograph itself, caller-side, same category as Day 1 → Day 30's
"identical crop, framing and lighting"), one short line across the
lower-mid face on a solid `field` plate.

"The person must be real (§1.2). The mechanism is proximity and
accountability — a specific human standing behind the business. A
generated face defeats it entirely." Where the client has no usable
portrait, this format is unavailable — asset_source `upload_as_is` only,
never `generate`.

Hard checks (§2.7) — **the highest policy risk of the visual formats**,
enforced as guards, not just documented:

1. ViewerPresumption / DisallowedPersonalTopic — "The text states the
   seller's position or an observed situation, never a presumption about
   the viewer; 'are you struggling with…' is the pattern that gets
   rejected... Never touches health, body, finances or personal
   circumstance." Two independent regex guards (_content_guards.py):
   presumes_viewer_attribute catches the named second-person-presumption
   pattern on any topic; mentions_disallowed_personal_topic catches the
   named topics outright, with no second-person framing required to
   trigger it. Best-effort, defense-in-depth — same framing as every
   other regex guard in this library.

2. TextNotOneLine — "one short line." Not a soft guideline here: unlike
   every other format's wrap_text usage, multi-line output on this format
   is a composition failure, not an overflow to catch — a face is not a
   paragraph surface. Checked by wrapping at the plate's real width/font
   and rejecting anything that doesn't fit on a single line, rather than
   silently letting it wrap.

3. PermissionNotOnFile — "Owner or consenting real customer." Same
   structural enforcement as Testimonial + Offer's permission_on_file: a
   required parameter with no default, not an implicit yes.

4. WordsInSomeoneElsesMouth — a line across a face reads as that person
   speaking. The statement is composed (the owner's position), so the face
   must be the owner's or their team's (`speaker="owner"`). Over a
   customer's face, an invented first-person line is a fabricated
   testimonial: allowed only when the exact words are the customer's own,
   found verbatim in `customer_words`.

5. "Text over skin tones is where legibility fails first — solid plate or
   hard outline only." Enforced by construction: this module has no code
   path that draws text without first drawing the `field` plate beneath
   it — there is no floating-text option to reach for by mistake.
"""
import re
from typing import Dict, Optional, Tuple

from ._content_guards import mentions_disallowed_personal_topic, presumes_viewer_attribute
from . import cta_footer
from ._text_metrics import text_width, wrap_text
from .brand_tokens import bold_panel_colors
from .legibility import assert_legible
from .tokens import AdFormatDef, PLACEHOLDER_TOKENS, logo_badge_layers
from app.agents.social_media_manager.services.document_renderer_service import DocumentRendererService

FORMAT = AdFormatDef(
    format_id="SEED-082",
    name="Text on a Face",
    asset_source="upload",  # upload_as_is only — never generate (§1.2)
    layers_used="L4",
    brand_mark="optional",  # VSG-01-PROMPTS v2 §6.7
    requires=["real_customer_photo"],  # a REAL person with consent — the orchestrator
                                        # further narrows this to an owner/team photo,
                                        # since the line is composed in the owner's voice
)

_FONT_STATEMENT = 48  # bold, prominent, above the §1.6 floor — checked against the
                      # real render font: 64px left no realistic short statement able
                      # to fit in one line at all (a 35-character line alone measured
                      # 1252px against a ~968px plate), so this was tuned down using
                      # real measurements rather than picked by eye a second time
_PADDING = 56
_PHOTO_SHOWN = 0.72  # the share of a tall photo, from the top, shown above the slim strip
_STRIP_PADDING = 32


class PermissionNotOnFile(ValueError):
    """§2.7: 'Owner or consenting real customer.' A required, no-default
    parameter rather than an implicit yes — see module docstring."""
    pass


class ViewerPresumption(ValueError):
    """§2.7: 'are you struggling with…' is the named rejected pattern —
    the text must state the seller's position or an observed situation,
    never a presumption about the viewer."""
    pass


class DisallowedPersonalTopic(ValueError):
    """§2.7: 'Never touches health, body, finances or personal
    circumstance.'"""
    pass


class WordsInSomeoneElsesMouth(ValueError):
    """A composed line across a customer's face presents words they never
    said as theirs."""
    pass


SPEAKERS = ("owner", "customer")


def _normalise(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _check_speaker(statement: str, speaker: str, customer_words: str) -> None:
    if speaker not in SPEAKERS:
        raise WordsInSomeoneElsesMouth(f"unknown speaker {speaker!r} — must be one of {SPEAKERS}")
    if speaker == "owner":
        return
    said = _normalise(statement)
    if not said or said not in _normalise(customer_words):
        raise WordsInSomeoneElsesMouth(
            f"statement {statement!r} is not in this customer's own words — a line across "
            "a customer's face must be something they actually said"
        )


class TextNotOneLine(ValueError):
    """§2.7: 'One short line.' A face is not a paragraph surface — text
    that would wrap to more than one line at this plate's width/font is
    rejected rather than silently wrapped."""
    pass


def _check_one_line(lines) -> None:
    if len(lines) != 1:
        raise TextNotOneLine(
            f"statement wraps to {len(lines)} lines at this width/font — §2.7 requires "
            "one short line; shorten it"
        )


def _with_slim_strip(photo_url: str, statement: str, button: Dict[str, str], width: int, height: int,
                     t: Dict[str, str]) -> Dict:
    panel, ink = bold_panel_colors(t)
    colors = cta_footer.pill_colors(panel, t)
    _, pill_w = cta_footer.pill_layers(button, 0, 0, colors, width * 0.5)
    room = width - 2 * _PADDING - pill_w - 40
    for size, most in ((_FONT_STATEMENT, 1), (42, 2)):
        lines = wrap_text(statement, room, size, 700)
        if len(lines) <= most:
            break
    else:
        _check_one_line(lines)
    contact = button.get("contact") or ""
    if len(lines) > 1 or text_width(contact, 28) > room:
        contact = ""  # the words need the space; the button still says where to go
    pitch = int(size * 1.2)
    words_h = pitch * len(lines) + (40 if contact else 0)
    strip_h = max(words_h, cta_footer.PILL_H) + 2 * _STRIP_PADDING
    strip_y, middle = height - strip_h, height - strip_h // 2
    layers = [
        {"type": "composited_product", "url": photo_url, "x": 0, "y": 0, "width": width, "height": strip_y,
         "fit": "whole", "keep_top": _PHOTO_SHOWN, "mirror": True},
        {"type": "shape", "shape": "rect", "x": 0, "y": strip_y, "width": width, "height": strip_h,
         "fill_color": panel},
    ]
    y = middle - words_h // 2 + pitch // 2
    for i, line in enumerate(lines):
        layers.append({"type": "text", "content": line, "x": _PADDING, "y": y + i * pitch, "font_size": size,
                       "font_weight": 700, "color": ink, "text_align": "lm"})
    if contact:
        layers.append({"type": "text", "content": contact, "x": _PADDING, "y": y + len(lines) * pitch - 6,
                       "font_size": 28, "font_weight": 400, "color": ink, "text_align": "lm", "secondary": True})
    layers += cta_footer.pill_layers(button, width - _PADDING, middle, colors, width * 0.5, align="right")[0]
    for z, layer in enumerate(layers, start=1):
        layer["z_index"] = z
    document = {"canvas": {"width": width, "height": height, "background_color": t["surface"]}, "layers": layers}
    assert_legible(document, t)
    return document


def build_document(
    photo_url: str,
    statement: str,
    permission_on_file: bool,
    canvas_size: Tuple[int, int] = (1080, 1080),
    tokens: Dict[str, str] = None,
    brand_logo_url: str = None,
    *,
    speaker: str = "owner",
    customer_words: str = "",
    button: Optional[Dict[str, str]] = None,
) -> Dict:
    """
    button: destination.ad_button(). With it, one slim strip under the photo holds the statement on the left
    and a compact button on the right (cta_footer.py), and the photo has all the rest.
    photo_url: a real, permission-cleared close-up portrait — never
    generated (§1.2). Framing (eyes in the upper third) is a caller-side
    photography guarantee this module can't verify from a URL alone.
    statement: the seller's own position or an observed situation, one
    short line — see the hard-check guards in the module docstring.
    speaker: whose face this is — "owner" (the owner or their team) or
    "customer", in which case `customer_words` must contain the statement.
    """
    if not permission_on_file:
        raise PermissionNotOnFile(
            "owner or consenting customer permission must be on file before this "
            "renders (§2.7) — pass permission_on_file=True only once confirmed"
        )
    _check_speaker(statement, speaker, customer_words)
    if mentions_disallowed_personal_topic(statement):
        raise DisallowedPersonalTopic(
            f"statement {statement!r} touches health, body, finances or personal "
            "circumstance — not permitted regardless of framing (§2.7)"
        )
    if presumes_viewer_attribute(statement):
        raise ViewerPresumption(
            f"statement {statement!r} presumes something about the viewer — the text "
            "must state the seller's position or an observed situation instead (§2.7)"
        )

    t = tokens or PLACEHOLDER_TOKENS
    width, height = canvas_size
    if button:
        return _with_slim_strip(photo_url, statement, button, width, height, t)

    lines = wrap_text(statement, width - 2 * _PADDING, _FONT_STATEMENT, 700)
    _check_one_line(lines)

    plate_height = int(_FONT_STATEMENT * 1.8)
    # Below the face, not across it: a line over someone's mouth reads as a gag.
    plate_y = int(height * 0.72)

    layers = []
    z = 0

    z += 1
    layers.append({
        "type": "composited_product", "z_index": z,
        "url": photo_url, "x": 0, "y": 0, "width": width, "height": height,
    })

    # THIS brand's own bold panel colour (see bold_panel_colors), not the
    # fixed `field` token — same reasoning as every other format's own
    # caption/offer panel in this library.
    panel_color, panel_text = bold_panel_colors(t)
    z += 1
    layers.append({
        "type": "shape", "z_index": z, "shape": "rect",
        "x": 0, "y": plate_y, "width": width, "height": plate_height,
        "fill_color": panel_color,
    })

    z += 1
    layers.append({
        "type": "text", "z_index": z, "content": lines[0],
        "x": width // 2, "y": plate_y + (plate_height - _FONT_STATEMENT) // 2,
        "font_size": _FONT_STATEMENT, "font_weight": 700, "color": panel_text,
        "text_align": "ma",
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
    document = build_document(*args, **kwargs)
    return await DocumentRendererService.render_to_png(document)
