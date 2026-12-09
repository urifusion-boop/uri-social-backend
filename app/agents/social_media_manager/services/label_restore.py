"""Put the customer's real label back onto the product the image model drew.

The image model draws a product's pack and label well from a clear reference, but small
print (phone numbers, websites, weights) comes out as look-alike digits: on a bottle a
tenth of the image tall, "+234 706 648 5458" came back as "...666 5456" (Macariusville,
9 Dec 2026). No prompt fixes that; the text is too small for the model to draw exactly.

So after the image is made, each product's label is found in it by matching it against the
real label in the customer's photo (SIFT features + a RANSAC homography), and the real
label is laid over the drawn one, warped to the same angle and shaded to the scene's light.
The model still draws the scene, the hands, the lighting and the pack; only the printed
label comes from the photo. Whenever the match is weak, oddly shaped, or the label is
covered by something (a hand, food), nothing is changed.
"""
from __future__ import annotations

import io
import json
import re
from typing import List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image

# A real match of a label the model drew from its reference finds well over a hundred of
# these (measured 154-178 on the Tamarind label); a chance match finds a handful.
MIN_INLIERS = 25
MIN_INLIER_SHARE = 0.25
# Below this the drawn region doesn't look like the label (covered by a hand, or drawn
# differently enough that laying the real one over it would show).
MIN_LIKENESS = 0.30
# How far the real label's colour balance moves toward the scene's light (L, a, b). Less
# than all the way, so the label's own colours survive.
LIGHT_MATCH = (0.6, 0.8, 0.8)
# Only the inside of the label is replaced: the edge of what gets laid over stays this share of
# the label's size in from its box, so the pack's own outline, seal and whatever is around it
# stay as drawn (a box drawn a little loose otherwise brought the photo's background along).
INSET = 0.05

Box = Tuple[float, float, float, float]  # x0, y0, x1, y1 as fractions of the picture


def _bgr(img: Image.Image) -> np.ndarray:
    return cv2.cvtColor(np.asarray(img.convert("RGB")), cv2.COLOR_RGB2BGR)


def label_box(product: Image.Image) -> Optional[Box]:
    """Where the printed label is on the product photo, as fractions; None if it has none.

    For a pouch, box or carton the whole printed front is its label."""
    from app.agents.social_media_manager.services.product_references import to_data_url, vision_models
    from app.services.AIService import client

    reader, _checker, effort = vision_models()

    small = product.copy()
    small.thumbnail((900, 900))
    prompt = (
        "This photo shows one product. Give the box around its printed label: the sticker or "
        "printed area carrying the brand, product name and text. For a pouch, box or carton whose "
        "whole front is printed, box that printed front. Keep the box INSIDE the product: no pack "
        "edge, seal, cap, shadow or background around it. Fractions of the photo's width and height, "
        "0 to 1, from the top left. If it has no printed label, use null.\n"
        'Reply with JSON only: {"box": [x0, y0, x1, y1]}'
    )
    try:
        resp = client.chat.completions.create(
            model=reader,
            messages=[{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": to_data_url(small, "JPEG"), "detail": "high"}},
                {"type": "text", "text": prompt},
            ]}],
            reasoning_effort=effort,
            max_completion_tokens=1800,
        )
        raw = resp.choices[0].message.content or ""
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        box = (json.loads(match.group(0)) if match else {}).get("box")
        return valid_box(box)
    except Exception as e:
        print(f"⚠️ Could not find the label on the product photo ({e})")
        return None


def valid_box(box) -> Optional[Box]:
    try:
        x0, y0, x1, y1 = (float(v) for v in box)
    except (TypeError, ValueError):
        return None
    x0, y0, x1, y1 = max(0.0, x0), max(0.0, y0), min(1.0, x1), min(1.0, y1)
    if x1 - x0 < 0.08 or y1 - y0 < 0.05:
        return None
    return (x0, y0, x1, y1)


def _convex_and_sane(quad: np.ndarray, ref_w: float, ref_h: float, canvas: Tuple[int, int]) -> bool:
    """The label's outline in the image: convex, not flipped, not stretched far out of shape,
    and a plausible size."""
    if not cv2.isContourConvex(quad.astype(np.float32)):
        return False
    w_top = np.linalg.norm(quad[1] - quad[0])
    w_bottom = np.linalg.norm(quad[2] - quad[3])
    h_left = np.linalg.norm(quad[3] - quad[0])
    h_right = np.linalg.norm(quad[2] - quad[1])
    if min(w_top, w_bottom, h_left, h_right) < 12:
        return False
    if max(w_top, w_bottom) / min(w_top, w_bottom) > 1.6 or max(h_left, h_right) / min(h_left, h_right) > 1.6:
        return False
    aspect_ref = ref_w / ref_h
    aspect = ((w_top + w_bottom) / 2) / ((h_left + h_right) / 2)
    if not (0.6 < aspect / aspect_ref < 1.6):
        return False
    area = cv2.contourArea(quad.astype(np.float32))
    return 0.001 * canvas[0] * canvas[1] < area < 0.5 * canvas[0] * canvas[1]


def _likeness(a: np.ndarray, b: np.ndarray, mask: np.ndarray) -> float:
    """Correlation of two grey images over the mask: about 1 when they show the same thing."""
    sel = mask > 200
    if sel.sum() < 200:
        return 0.0
    x = cv2.GaussianBlur(a, (0, 0), 1.5)[sel].astype(np.float32)
    y = cv2.GaussianBlur(b, (0, 0), 1.5)[sel].astype(np.float32)
    x -= x.mean()
    y -= y.mean()
    d = float(np.sqrt((x * x).sum() * (y * y).sum()))
    return float((x * y).sum() / d) if d else 0.0


def put_back(scene: np.ndarray, product: Image.Image, box: Box, name: str = "") -> Tuple[np.ndarray, bool]:
    """(scene, done): the scene with the real label laid over the drawn one, or unchanged."""
    ref = _bgr(product)
    rh, rw = ref.shape[:2]
    x0, y0, x1, y1 = int(box[0] * rw), int(box[1] * rh), int(box[2] * rw), int(box[3] * rh)
    area = np.zeros((rh, rw), np.uint8)
    area[y0:y1, x0:x1] = 255
    dx, dy = int(INSET * (x1 - x0)), int(INSET * (y1 - y0))
    inner = np.zeros((rh, rw), np.uint8)
    inner[y0 + dy:y1 - dy, x0 + dx:x1 - dx] = 255

    sift = cv2.SIFT_create(nfeatures=5000)
    kr, dr = sift.detectAndCompute(cv2.cvtColor(ref, cv2.COLOR_BGR2GRAY), area)
    gray_scene = cv2.cvtColor(scene, cv2.COLOR_BGR2GRAY)
    ks, ds = sift.detectAndCompute(gray_scene, None)
    if dr is None or ds is None or len(kr) < MIN_INLIERS or len(ks) < MIN_INLIERS:
        print(f"🏷️ {name or 'Label'}: too little detail to match — left as drawn")
        return scene, False
    pairs = cv2.BFMatcher().knnMatch(dr, ds, k=2)
    good = [p[0] for p in pairs if len(p) == 2 and p[0].distance < 0.75 * p[1].distance]
    if len(good) < MIN_INLIERS:
        print(f"🏷️ {name or 'Label'}: not found in the image ({len(good)} matches) — left as drawn")
        return scene, False
    src = np.float32([kr[g.queryIdx].pt for g in good]).reshape(-1, 1, 2)
    dst = np.float32([ks[g.trainIdx].pt for g in good]).reshape(-1, 1, 2)
    H, inliers = cv2.findHomography(src, dst, cv2.RANSAC, 4.0)
    n_in = int(inliers.sum()) if inliers is not None else 0
    if H is None or n_in < MIN_INLIERS or n_in < MIN_INLIER_SHARE * len(good):
        print(f"🏷️ {name or 'Label'}: weak match ({n_in}/{len(good)}) — left as drawn")
        return scene, False

    corners = np.float32([[x0, y0], [x1, y0], [x1, y1], [x0, y1]]).reshape(-1, 1, 2)
    quad = cv2.perspectiveTransform(corners, H).reshape(-1, 2)
    sh, sw = scene.shape[:2]
    if not _convex_and_sane(quad, x1 - x0, y1 - y0, (sw, sh)):
        print(f"🏷️ {name or 'Label'}: matched an odd shape — left as drawn")
        return scene, False

    warped = cv2.warpPerspective(ref, H, (sw, sh), flags=cv2.INTER_LANCZOS4)
    mask = cv2.warpPerspective(inner, H, (sw, sh), flags=cv2.INTER_LINEAR)
    likeness = _likeness(cv2.cvtColor(warped, cv2.COLOR_BGR2GRAY), gray_scene, mask)
    if likeness < MIN_LIKENESS:
        print(f"🏷️ {name or 'Label'}: covered or drawn differently (likeness {likeness:.2f}) — left as drawn")
        return scene, False

    # Shade the real label to the scene's light, then blend it in with a soft edge.
    sel = mask > 200
    real = cv2.cvtColor(warped, cv2.COLOR_BGR2LAB).astype(np.float32)
    drawn = cv2.cvtColor(scene, cv2.COLOR_BGR2LAB).astype(np.float32)
    for c, k in enumerate(LIGHT_MATCH):
        real[..., c] += k * (drawn[..., c][sel].mean() - real[..., c][sel].mean())
    warped = cv2.cvtColor(np.clip(real, 0, 255).astype(np.uint8), cv2.COLOR_LAB2BGR)
    soft = cv2.GaussianBlur(cv2.erode(mask, np.ones((3, 3), np.uint8)), (0, 0), 3.0)
    soft = soft.astype(np.float32)[..., None] / 255.0
    out = (warped * soft + scene * (1 - soft)).astype(np.uint8)
    print(f"🏷️ {name or 'Label'}: real label put back ({n_in} matching points, likeness {likeness:.2f})")
    return out, True


def restore_labels(image_bytes: bytes, products: List[dict]) -> Optional[bytes]:
    """The image (PNG bytes) with each product's real label put back, or None when none was."""
    scene = cv2.imdecode(np.frombuffer(image_bytes, np.uint8), cv2.IMREAD_COLOR)
    if scene is None:
        return None
    changed = False
    for p in products:
        if not p.get("box"):
            continue
        try:
            scene, done = put_back(scene, p["image"], p["box"], p.get("name", ""))
            changed = changed or done
        except Exception as e:
            print(f"⚠️ Label put-back failed for {p.get('name') or 'a product'} ({e}) — left as drawn")
    if not changed:
        return None
    ok, buf = cv2.imencode(".png", scene)
    return buf.tobytes() if ok else None


def restore_in_data_url(image_data_url: str, products: List[dict]) -> str:
    """restore_labels for a data URL; returns a webp data URL, or the input unchanged."""
    import base64

    raw = base64.b64decode(image_data_url.split(",", 1)[1])
    out = restore_labels(raw, products)
    if out is None:
        return image_data_url
    buf = io.BytesIO()
    Image.open(io.BytesIO(out)).convert("RGB").save(buf, format="WEBP", quality=95)
    return "data:image/webp;base64," + base64.b64encode(buf.getvalue()).decode()
