"""
The strip along the bottom of an ad that says who it's from and what to do next: the brand's logo
(or its website / name) on one side, the ad's button on the other.

The button is the brand's REAL ad destination (destination.ad_button): its words match the button
Meta puts under the ad, and the website shown is the one a tap opens. An ad never says "Visit our
website" when a tap opens WhatsApp.

The strip is light, so a logo reads on it; a logo that is itself white gets the brand's deep colour
instead (logo_is_light, worked out from the logo file by the caller).
"""
from typing import Dict, List, Optional, Tuple

from app.utils.fonts import text_width
from .brand_logo import SIZE_SCALE
from .brand_tokens import bold_panel_colors

FAMILY = "Inter"
HEIGHT = 136
PAD = 48
_GAP = 28
_PILL_H = 80
_PILL_ICON = 34
_LOGO_W, _LOGO_H = 220, 76
_SMALLEST = 28  # legibility.MIN_SECONDARY_FONT_SIZE


def _fit(text: str, weight: int, largest: int, room: float) -> Optional[int]:
    """The largest size `text` fits `room` at, or None when even the smallest is too wide."""
    for size in range(largest, _SMALLEST - 1, -2):
        if text_width(text, FAMILY, size, weight) <= room:
            return size
    return None


def footer_layers(
    button: Dict[str, str], business_name: str, brand_logo_url: Optional[str],
    canvas_size: Tuple[int, int], tokens: Dict[str, str], z: int,
    logo_position: str = "", logo_size: str = "", logo_is_light: bool = False,
) -> Tuple[List[Dict], int]:
    """button: destination.ad_button()'s {"text", "contact", "icon"}. The logo keeps the side and size
    the brand chose in its Playbook; the button takes the other side."""
    width, height = canvas_size
    top = height - HEIGHT
    middle = top + HEIGHT // 2
    deep, on_deep = bold_panel_colors(tokens)
    dark = bool(brand_logo_url and logo_is_light)
    strip, ink = (deep, on_deep) if dark else ("#FFFFFF", tokens["ink"])
    pill, pill_ink = ("#FFFFFF", tokens["ink"]) if dark else (deep, on_deep)

    layers: List[Dict] = [{"type": "shape", "shape": "rect", "x": 0, "y": top, "width": width,
                           "height": HEIGHT, "fill_color": strip}]
    logo_right = bool(brand_logo_url) and str(logo_position or "").endswith("right")

    icon = button.get("icon") or ""
    icon_room = _PILL_ICON + 14 if icon else 0
    label = button["text"]
    label_size = _fit(label, 700, 34, width - 2 * PAD - 76 - icon_room) or _SMALLEST
    pill_w = int(text_width(label, FAMILY, label_size, 700)) + icon_room + 76
    pill_x = PAD if logo_right else width - PAD - pill_w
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

    # What's left of the strip beside the button.
    free_x0, free_x1 = (pill_x + pill_w + _GAP, width - PAD) if logo_right else (PAD, pill_x - _GAP)
    contact = button.get("contact") or ""
    if brand_logo_url:
        scale = SIZE_SCALE.get(str(logo_size or "").strip().lower(), 1.0)
        logo_w = min(int(_LOGO_W * scale), free_x1 - free_x0)
        logo_h = int(_LOGO_H * scale)
        layers.append({"type": "brand_asset", "url": brand_logo_url,
                       "x": free_x1 - logo_w if logo_right else free_x0, "y": middle - logo_h // 2,
                       "width": logo_w, "height": logo_h, "align_x": 1.0 if logo_right else 0.0, "trim": True})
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
