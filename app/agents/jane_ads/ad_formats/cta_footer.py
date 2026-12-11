"""
What an ad tells people to do next, drawn as part of its own design.

The words are the brand's REAL ad destination (destination.ad_button): they match the button Meta puts
under the ad, and the website shown is the one a tap opens. An ad never says "Visit our website" when a
tap opens WhatsApp.

How it looks depends on the ad (LOOKS):
- "button": a compact button with the website beside it, on the ad's own panel colour, for ads that ask
  people to act (a price, an offer, a solution);
- "line": one slim line of text with an arrow, for ads that make a point or show work, where a button
  would only be in the way;
- "under": one compact button on the picture, under the card, so a receipt stays a receipt.

The logo is not part of this: it goes where the brand chose in its Playbook (logo_box). It only shares
this row when the brand chose a bottom position.
"""
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from app.utils.fonts import text_width
from .brand_logo import SIZE_SCALE
from .brand_tokens import bold_panel_colors, contrast_ratio

FAMILY = "Inter"
LOOKS = {
    "SEED-080": "button", "SEED-089": "button", "SEED-096": "button", "SEED-074": "button",
    "SEED-088": "button", "SEED-101": "button", "SEED-082": "button",
    "SEED-075": "under", "SEED-081": "under", "SEED-097": "under",
    "SEED-098": "line", "SEED-093": "line", "SEED-078": "line", "SEED-083": "line",
}
ROOM = {"button": 112, "line": 76, "under": 112}  # what the row takes off the bottom of the ad
PAD = 56  # the left edge of most styles' own text
EDGE = 44  # clear space between the row (or the logo) and the edge of the ad
PILL_H = 60
_FONT, _SMALLEST = 30, 28  # legibility.MIN_SECONDARY_FONT_SIZE
_ICON = 26
_GAP = 24
_UNDER_GAP = 32  # between a card and the button under it
_LOGO_W, _LOGO_H = 140, 56

_PICTURES = ("ai_generated_background", "composited_product")
_FADE = 190  # how far above the row a picture starts to fade


@dataclass
class Place:
    """Where the row goes: on the colour `ground`, between `left` and `right`, centred on `middle`."""
    ground: str
    left: int
    right: int
    middle: int


def middle_of_row(height: int, look: str) -> int:
    return height - EDGE - (PILL_H if look != "line" else _FONT) // 2


# ── The logo ──────────────────────────────────────────────────────────────

def logo_side(position: str) -> str:
    """"left", "center" or "right", from the Playbook's logo position."""
    side = str(position or "").strip().lower().rpartition("_")[2]
    return side if side in ("left", "center", "right") else "left"


def logo_on_top(position: str) -> bool:
    return not str(position or "").strip().lower().startswith("bottom")


def logo_size_px(size: str) -> Tuple[int, int]:
    scale = SIZE_SCALE.get(str(size or "").strip().lower(), 1.0)
    return int(_LOGO_W * scale), int(_LOGO_H * scale)


def logo_layer(url: str, position: str, size: str, top: int, width: int, left: int = EDGE + 4) -> Dict:
    """The brand's logo at the top of an ad (or of a picture in it), on the side the brand chose."""
    w, h = logo_size_px(size)
    side = logo_side(position)
    x = {"left": left, "center": (width - w) // 2, "right": width - left - w}[side]
    return {"type": "brand_asset", "url": url, "x": x, "y": top, "width": w, "height": h, "trim": True,
            "align_x": {"left": 0.0, "center": 0.5, "right": 1.0}[side]}


# ── Making the place ──────────────────────────────────────────────────────

def _solid(layer: Dict) -> bool:
    return layer.get("type") == "shape" and len(layer.get("fill_color") or "") == 7


def shift(layers: List[Dict], by: int) -> None:
    for layer in layers:
        for key in ("y", "y1", "y2", "cy"):
            if key in layer:
                layer[key] += by
        if layer.get("points"):
            layer["points"] = [(x, y + by) for x, y in layer["points"]]


def blend_down(document: Dict, height: int, tokens: Dict[str, str], look: str = "button") -> Place:
    """Carries the design of `document` on down to `height` and returns the place it made there: the panel
    or plain colour it ends in goes on, and a picture runs to the edge, fading into the brand's colour."""
    width, top = document["canvas"]["width"], document["canvas"]["height"]
    document["canvas"]["height"] = height
    layers = document["layers"]
    place = Place(document["canvas"]["background_color"], PAD, width - PAD, middle_of_row(height, look))
    last = [l for l in layers if (l.get("type") in _PICTURES or _solid(l))
            and l.get("x", 0) <= 0 and l.get("x", 0) + (l.get("width") or 0) >= width
            and l.get("y", 0) < top - 1 <= l.get("y", 0) + (l.get("height") or 0)]
    layer = max(last, key=lambda l: l.get("z_index", 0), default=None)
    z = layer.get("z_index", 0) if layer else 0
    if layer and layer["type"] in _PICTURES:
        layer["height"] = height - layer.get("y", 0)
        place.ground = bold_panel_colors(tokens)[0]
        layers += fade_layers(width, height, place.ground, z)
        return place
    if layer:
        place.ground = layer["fill_color"]
    layers.append({"type": "shape", "shape": "rect", "x": 0, "y": top, "width": width,
                   "height": height - top, "fill_color": place.ground, "z_index": z + 0.5})
    return place


def fade_layers(width: int, height: int, color: str, z: float) -> List[Dict]:
    """A picture's bottom melting into `color`, drawn straight over the layer at `z`."""
    top = height - 116
    steps = [(top - _FADE, 0), (top - _FADE // 2, 70), (top + 8, 226), (top + 40, 250), (height, 255)]
    return [{"type": "shape", "shape": "vgradient", "x": 0, "y": y0, "width": width, "height": y1 - y0,
             "color": color, "from_alpha": a0, "to_alpha": a1, "z_index": z + 0.5}
            for (y0, a0), (y1, a1) in zip(steps, steps[1:])]


def card_on_picture(document: Dict, height: int, tokens: Dict[str, str], logo_height: int) -> Optional[Tuple[Place, bool]]:
    """For an ad that is a card on a picture: the picture fills the whole ad, and the card moves to the
    middle of the ad, under the logo, with the button close below it. Returns (the button's place, whether
    the logo has room above the card), or None when this ad has no such card."""
    width = document["canvas"]["width"]
    layers = document["layers"]
    picture = next((l for l in layers if l.get("type") == "ai_generated_background"), None)
    cards = [l for l in layers if _solid(l) and l.get("shape") == "rounded_rect" and l["width"] >= width * 0.8]
    if not picture or not cards:
        return None
    card = max(cards, key=lambda l: l["width"] * l["height"])
    group, low = card["height"] + _UNDER_GAP + PILL_H, height - EDGE
    high = EDGE + logo_height + 28 if logo_height else EDGE
    fits = group <= low - high
    if not fits:
        high = 24
    if group > low - high:
        return None
    y = max(high, (height - group) // 2)  # the middle of the ad, unless the logo needs the space
    by = min(y, low - group) - card["y"]
    shift([l for l in layers if l is not picture], by)
    document["canvas"]["height"] = picture["height"] = height
    return Place(bold_panel_colors(tokens)[0], card["x"], card["x"] + card["width"],
                 card["y"] + card["height"] + _UNDER_GAP + PILL_H // 2), fits


# ── Drawing the row ───────────────────────────────────────────────────────

def _fit(text: str, weight: int, largest: int, room: float) -> Optional[int]:
    """The largest size `text` fits `room` at, or None when even the smallest is too wide."""
    for size in range(largest, _SMALLEST - 1, -2):
        if text_width(text, FAMILY, size, weight) <= room:
            return size
    return None


def said_as_a_line(button: Dict[str, str]) -> Tuple[str, str]:
    """("Learn more at ", "urisocial.com"): the button's words and where they lead, as one sentence."""
    words = button["text"][:1] + button["text"][1:].lower() if button.get("icon") == "arrow-right" else button["text"]
    contact = button.get("contact") or ""
    if not contact:
        return "", words
    return (f"{words} at " if button.get("icon") == "arrow-right" else f"{words}: "), contact


def _text(content: str, x: float, y: int, size: int, weight: int, color: str) -> Dict:
    return {"type": "text", "content": content, "font_family": FAMILY, "font_size": size, "font_weight": weight,
            "color": color, "x": int(x), "y": y, "text_align": "lm", "secondary": True}


def _phrase(button: Dict[str, str], room: float, one_piece: bool) -> Tuple[float, List]:
    """(width, pieces) of the words with their icon: an arrow follows them, a network's mark leads them.
    one_piece: the button's words alone, without where they lead."""
    icon = button.get("icon") or ""
    icon_room = _ICON + 12 if icon else 0
    lead, strong = ("", button["text"]) if one_piece else said_as_a_line(button)
    size = next((s for s in (_FONT, _SMALLEST)
                 if text_width(lead, FAMILY, s, 400) + text_width(strong, FAMILY, s, 600) + icon_room <= room), None)
    if size is None and lead:
        return _phrase(button, room, True)
    size = size or _SMALLEST
    lead_w, strong_w = text_width(lead, FAMILY, size, 400), text_width(strong, FAMILY, size, 600)
    pieces, x = [], 0.0
    if icon and icon != "arrow-right":
        pieces.append(("icon", icon, 0))
        x = icon_room
    if lead:
        pieces.append(("text", lead, x, size, 400))
    pieces.append(("text", strong, x + lead_w, size, 600))
    if icon == "arrow-right":
        pieces.append(("icon", icon, lead_w + strong_w + 12))
    return lead_w + strong_w + icon_room, pieces


def _draw(pieces: List, x: float, middle: int, color: str) -> List[Dict]:
    return [{"type": "icon", "name": p[1], "x": int(x + p[2]), "y": middle - _ICON // 2, "size": _ICON, "color": color}
            if p[0] == "icon" else _text(p[1], x + p[2], middle, p[3], p[4], color) for p in pieces]


def pill_colors(ground: str, tokens: Dict[str, str]) -> Tuple[str, str]:
    """(the button, its words), readable on `ground`: the brand's colour, or white on the brand's colour."""
    deep, on_deep = bold_panel_colors(tokens)
    if contrast_ratio(deep, ground) >= 2.2:
        return deep, on_deep
    if contrast_ratio("#FFFFFF", ground) > contrast_ratio(tokens["ink"], ground):
        return "#FFFFFF", deep if contrast_ratio(deep, "#FFFFFF") >= 7 else tokens["ink"]
    return tokens["ink"], "#FFFFFF"


def pill_layers(button: Dict[str, str], x: float, middle: int, colors: Tuple[str, str], room: float,
                one_piece: bool = True, align: str = "left") -> Tuple[List[Dict], int]:
    """(layers, width) of the compact button. x: its left edge, right edge or centre, by `align`."""
    inner, pieces = _phrase(button, room - 60, one_piece)
    width = int(inner) + 60
    left = int(x - {"left": 0, "center": width / 2, "right": width}[align])
    return [{"type": "shape", "shape": "rounded_rect", "x": left, "y": middle - PILL_H // 2, "width": width,
             "height": PILL_H, "corner_radius": PILL_H // 2, "fill_color": colors[0]},
            *_draw(pieces, left + 30, middle, colors[1])], width


def row_layers(button: Dict[str, str], business_name: str, place: Place, tokens: Dict[str, str], look: str,
               z: float, logo: Optional[Dict] = None, centred: bool = False) -> List[Dict]:
    """The row itself. logo: a brand_asset layer (logo_layer) that shares the row because the brand chose
    a bottom position; the words then take the other side."""
    ground, left, right, middle = place.ground, place.left, place.right, place.middle
    ink = max(("#FFFFFF", tokens["ink"]), key=lambda c: contrast_ratio(c, ground))
    layers: List[Dict] = []
    words_right = False
    if logo:
        words_right = logo.get("align_x") == 0.0
        logo = {**logo, "y": middle - logo["height"] // 2, "align_x": 0.0 if words_right else 1.0,
                "x": left if words_right else right - logo["width"]}
        layers.append(logo)
        left, right = (left + logo["width"] + _GAP, right) if words_right else (left, right - logo["width"] - _GAP)
    if look == "under":
        x, align = (right, "right") if words_right else (left, "left") if logo else ((left + right) / 2, "center")
        layers += pill_layers(button, x, middle, bold_panel_colors(tokens), right - left, False, align)[0]
    elif look == "line":
        deep = bold_panel_colors(tokens)[0]
        color = deep if ink != "#FFFFFF" and contrast_ratio(deep, ground) >= 7 else ink
        width, pieces = _phrase(button, right - left, False)
        x = (left + right - width) / 2 if centred and not logo else right - width if words_right else left
        layers += _draw(pieces, x, middle, color)
    else:
        pill, width = pill_layers(button, right if words_right else left, middle, pill_colors(ground, tokens),
                                  right - left, align="right" if words_right else "left")
        layers += pill
        beside = button.get("contact") or ("" if logo else business_name or "")
        room = right - left - width - _GAP
        size = _fit(beside, 500, _FONT, room) if beside else None
        if size:
            x = right - width - _GAP - text_width(beside, FAMILY, size, 500) if words_right else left + width + _GAP
            layers.append(_text(beside, x, middle, size, 500, ink))
    for layer in layers:
        z += 1
        layer["z_index"] = z
    return layers
