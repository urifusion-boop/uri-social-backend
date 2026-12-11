"""
The bottom of an ad that says who it's from and what to do next: the brand's logo (or its website /
name) on one side, the ad's button on the other.

The button is the brand's REAL ad destination (destination.ad_button): its words match the button
Meta puts under the ad, and the website shown is the one a tap opens. An ad never says "Visit our
website" when a tap opens WhatsApp.

It is part of the design, never a strip stuck under it (blend_down), and goes where that design has a
place for it:
- an ad that is a card on a background: inside the card, as its last line;
- an ad that ends in a panel or plain colour: that same panel carries on down and holds it;
- a picture to the edge: the picture runs on behind it, fading into the brand's colour.
"""
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from app.utils.fonts import text_width
from .brand_logo import SIZE_SCALE
from .brand_tokens import bold_panel_colors, contrast_ratio

FAMILY = "Inter"
HEIGHT = 136
PAD = 56  # the left edge of most styles' own text
_GAP = 28
_PILL_H = 80
_PILL_ICON = 34
_LOGO_W, _LOGO_H = 220, 76
_SMALLEST = 28  # legibility.MIN_SECONDARY_FONT_SIZE


_PICTURES = ("ai_generated_background", "composited_product")
_FADE = 210  # how far above the words a picture starts to fade


@dataclass
class Place:
    """Where the website and button go: on the colour `ground`, between `left` and `right`, centred on
    `middle`."""
    ground: str
    left: int
    right: int
    middle: int


def _solid(layer: Dict) -> bool:
    return layer.get("type") == "shape" and len(layer.get("fill_color") or "") == 7


def blend_down(document: Dict, height: int, tokens: Dict[str, str]) -> Place:
    """Carries the design of `document` on down to `height` and returns the place it made there."""
    width, top = document["canvas"]["width"], document["canvas"]["height"]
    document["canvas"]["height"] = height
    layers = document["layers"]
    place = Place(document["canvas"]["background_color"], PAD, width - PAD, top + HEIGHT // 2)
    last = [l for l in layers if (l.get("type") in _PICTURES or _solid(l))
            and l.get("x", 0) <= 0 and l.get("x", 0) + (l.get("width") or 0) >= width
            and l.get("y", 0) < top - 1 <= l.get("y", 0) + (l.get("height") or 0)]
    layer = max(last, key=lambda l: l.get("z_index", 0), default=None)
    z = layer.get("z_index", 0) if layer else 0
    if layer and layer["type"] in _PICTURES:
        tall = height - layer.get("y", 0)
        if layer.get("keep_top"):  # the same size of face, with more of the photo under it
            layer["keep_top"] = min(1.0, layer["keep_top"] * tall / layer["height"])
        layer["height"] = tall
    cards = [l for l in layers if _solid(l) and l.get("shape") == "rounded_rect" and l.get("width", 0) >= width * 0.8
             and l.get("height", 0) >= top * 0.25]
    if cards:
        card = max(cards, key=lambda l: l["width"] * l["height"])
        bottom = card["y"] + card["height"]
        if bottom < top and card["x"] > 0:
            # The card was centred in the shorter canvas, so growing it by HEIGHT centres it in the full one.
            card["height"] += HEIGHT
            inside = [l["x"] for l in layers if l.get("type") == "text" and not l.get("text_align")
                      and card["y"] <= l.get("y", 0) <= bottom]
            pad = max(36, min(inside, default=0) - card["x"])
            return Place(card["fill_color"], card["x"] + pad, card["x"] + card["width"] - pad,
                         bottom + HEIGHT - pad - _PILL_H // 2)
    if layer and layer["type"] in _PICTURES:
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
    top = height - HEIGHT
    steps = [(top - _FADE, 0), (top - _FADE // 2, 70), (top + 10, 226), (top + 50, 250), (height, 255)]
    return [{"type": "shape", "shape": "vgradient", "x": 0, "y": y0, "width": width, "height": y1 - y0,
             "color": color, "from_alpha": a0, "to_alpha": a1, "z_index": z + 0.5}
            for (y0, a0), (y1, a1) in zip(steps, steps[1:])]


def _fit(text: str, weight: int, largest: int, room: float) -> Optional[int]:
    """The largest size `text` fits `room` at, or None when even the smallest is too wide."""
    for size in range(largest, _SMALLEST - 1, -2):
        if text_width(text, FAMILY, size, weight) <= room:
            return size
    return None


def footer_layers(
    button: Dict[str, str], business_name: str, brand_logo_url: Optional[str],
    place: Place, tokens: Dict[str, str], z: int,
    logo_position: str = "", logo_size: str = "", logo_look: str = "as_is",
) -> Tuple[List[Dict], int]:
    """button: destination.ad_button()'s {"text", "contact", "icon"}. The logo keeps the side and size
    the brand chose in its Playbook; the button takes the other side.
    place: where it goes and on what colour (blend_down).
    logo_look: "as_is", "tint" (one colour) or "plate", whichever can be read on that colour."""
    ground, left, right, middle = place.ground, place.left, place.right, place.middle
    deep, on_deep = bold_panel_colors(tokens)
    ink = max(("#FFFFFF", tokens["ink"]), key=lambda c: contrast_ratio(c, ground))
    if contrast_ratio(deep, ground) >= 2.2:
        pill, pill_ink = deep, on_deep
    elif ink == "#FFFFFF":
        pill, pill_ink = "#FFFFFF", deep if contrast_ratio(deep, "#FFFFFF") >= 7 else tokens["ink"]
    else:
        pill, pill_ink = tokens["ink"], "#FFFFFF"

    layers: List[Dict] = []
    logo_right = bool(brand_logo_url) and str(logo_position or "").endswith("right")

    icon = button.get("icon") or ""
    icon_room = _PILL_ICON + 14 if icon else 0
    label = button["text"]
    label_size = _fit(label, 700, 34, right - left - 76 - icon_room) or _SMALLEST
    pill_w = int(text_width(label, FAMILY, label_size, 700)) + icon_room + 76
    pill_x = left if logo_right else right - pill_w
    pill_y = middle - _PILL_H // 2
    layers.append({"type": "shape", "shape": "rounded_rect", "x": pill_x, "y": pill_y, "width": pill_w,
                   "height": _PILL_H, "corner_radius": _PILL_H // 2, "fill_color": pill})
    arrow = icon == "arrow-right"  # an arrow follows the words; a network's mark leads them
    text_x = pill_x + 38 + (0 if arrow else icon_room)
    layers.append({"type": "text", "content": label, "font_family": FAMILY, "font_size": label_size,
                   "font_weight": 700, "color": pill_ink, "x": text_x, "y": middle, "text_align": "lm",
                   "secondary": True})
    if icon:
        icon_x = pill_x + pill_w - 38 - _PILL_ICON if arrow else pill_x + 38
        layers.append({"type": "icon", "name": icon, "x": icon_x, "y": middle - _PILL_ICON // 2,
                       "size": _PILL_ICON, "color": pill_ink})

    # What's left beside the button.
    free_x0, free_x1 = (pill_x + pill_w + _GAP, right) if logo_right else (left, pill_x - _GAP)
    contact = button.get("contact") or ""
    if brand_logo_url:
        scale = SIZE_SCALE.get(str(logo_size or "").strip().lower(), 1.0)
        logo_w = min(int(_LOGO_W * scale), free_x1 - free_x0)
        logo_h = int(_LOGO_H * scale)
        layers.append({"type": "brand_asset", "url": brand_logo_url,
                       "x": free_x1 - logo_w if logo_right else free_x0, "y": middle - logo_h // 2,
                       "width": logo_w, "height": logo_h, "align_x": 1.0 if logo_right else 0.0, "trim": True,
                       **({"tint": ink} if logo_look == "tint" else {"plate": True} if logo_look == "plate" else {})})
        if logo_right:
            free_x1 -= logo_w + _GAP
        else:
            free_x0 += logo_w + _GAP
        size = _fit(contact, 600, 34, free_x1 - free_x0) if contact else None
        if size:  # beside the button, so "where" and "what to do" read together
            layers.append({"type": "text", "content": contact, "font_family": FAMILY, "font_size": size,
                           "font_weight": 600, "color": ink, "x": free_x0 if logo_right else free_x1,
                           "y": middle, "text_align": "lm" if logo_right else "rm", "secondary": True})
    else:
        for words in (contact, business_name or ""):
            size = _fit(words, 700, 38, free_x1 - free_x0) if words else None
            if size:
                layers.append({"type": "text", "content": words, "font_family": FAMILY, "font_size": size,
                               "font_weight": 700, "color": ink, "x": free_x0, "y": middle,
                               "text_align": "lm", "secondary": True})
                break

    for layer in layers:
        z += 1
        layer["z_index"] = z
    return layers, z
