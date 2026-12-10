"""The real label is laid back over the one the image model drew, and only when it's safe."""
import asyncio
import base64
import io
from unittest.mock import patch

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from app.agents.social_media_manager.services import label_restore as lr


def _label(seed=0, number="5458"):
    """A label with artwork and small print, like a real product sticker."""
    rng = np.random.default_rng(seed)
    img = Image.new("RGB", (400, 560), (250, 250, 245))
    d = ImageDraw.Draw(img)
    for _ in range(60):
        x, y = rng.integers(0, 380), rng.integers(0, 330)
        r = int(rng.integers(6, 28))
        d.ellipse((x, y, x + r, y + r), fill=tuple(int(v) for v in rng.integers(0, 255, 3)))
    font = ImageFont.load_default(size=30)
    for i in range(5):
        d.text((20, 360 + i * 38), f"+234 706 {number}", fill=(20, 20, 20), font=font)
    return img


def _product(label, seed=1):
    """The customer's photo: the label on a bottle against a backdrop."""
    rng = np.random.default_rng(seed)
    bg = np.clip(130 + rng.normal(0, 25, (900, 600, 3)), 0, 255).astype("uint8")
    photo = Image.fromarray(bg)
    photo.paste(label, (100, 200))
    return photo, (100 / 600, 200 / 900, 500 / 600, 760 / 900)


def _scene_with(label, angle=8, scale=0.45, cover=False):
    """A generated scene showing `label` smaller and turned, as the image model would."""
    rng = np.random.default_rng(5)
    scene = np.clip(90 + rng.normal(0, 35, (1350, 1080, 3)), 0, 255).astype("uint8")
    lab = cv2.cvtColor(np.asarray(label), cv2.COLOR_RGB2BGR)
    h, w = lab.shape[:2]
    M = cv2.getRotationMatrix2D((w / 2, h / 2), angle, scale)
    M[:, 2] += (540 - w / 2, 700 - h / 2)
    warped = cv2.warpAffine(lab, M, (1080, 1350))
    mask = cv2.warpAffine(np.full((h, w), 255, np.uint8), M, (1080, 1350)) > 0
    scene[mask] = warped[mask]
    if cover:
        ys, xs = np.where(mask)
        scene[ys.min():ys.min() + int(0.7 * (ys.max() - ys.min())), xs.min():xs.max()] = (40, 90, 160)
    return scene, M


def _png(arr):
    ok, buf = cv2.imencode(".png", arr)
    return buf.tobytes()


def test_wrong_small_print_is_replaced_by_the_real_label():
    real = _label(number="5458")
    drawn = _label(number="5456")  # same design, misdrawn digits
    photo, box = _product(real)
    scene, M = _scene_with(drawn)
    out = lr.restore_labels(_png(scene), [{"image": photo, "box": box, "name": "Tamarind"}])
    assert out is not None
    result = cv2.imdecode(np.frombuffer(out, np.uint8), cv2.IMREAD_COLOR)
    expected, _ = _scene_with(real)
    # Where the drawn digits differ from the real ones, the result now shows the real ones.
    differs = np.abs(expected.astype(int) - scene.astype(int)).sum(axis=2) > 60
    ys, xs = np.where(differs)
    region = (slice(ys.min() - 4, ys.max() + 4), slice(xs.min() - 4, xs.max() + 4))

    def corr(a, b):
        a = cv2.cvtColor(a[region], cv2.COLOR_BGR2GRAY).astype(float)
        b = cv2.cvtColor(b[region], cv2.COLOR_BGR2GRAY).astype(float)
        a, b = a - a.mean(), b - b.mean()
        return (a * b).sum() / np.sqrt((a * a).sum() * (b * b).sum())

    assert corr(result, expected) > 0.8
    assert corr(result, expected) > corr(result, scene)
    # On the very pixels where the digits differ, the result is far closer to the real ones.
    to_real = np.abs(result.astype(int) - expected.astype(int)).sum(axis=2)[differs].mean()
    to_drawn = np.abs(result.astype(int) - scene.astype(int)).sum(axis=2)[differs].mean()
    assert to_real < 0.5 * to_drawn


def test_a_label_covered_by_something_is_left_alone():
    photo, box = _product(_label())
    scene, _ = _scene_with(_label(), cover=True)
    assert lr.restore_labels(_png(scene), [{"image": photo, "box": box}]) is None


def test_a_scene_without_the_product_is_left_alone():
    photo, box = _product(_label())
    rng = np.random.default_rng(9)
    scene = np.clip(120 + rng.normal(0, 40, (1350, 1080, 3)), 0, 255).astype("uint8")
    assert lr.restore_labels(_png(scene), [{"image": photo, "box": box}]) is None


def test_a_differently_designed_label_is_left_alone():
    photo, box = _product(_label(seed=0))
    scene, _ = _scene_with(_label(seed=42))
    assert lr.restore_labels(_png(scene), [{"image": photo, "box": box}]) is None


def test_products_without_a_box_are_skipped():
    scene, _ = _scene_with(_label())
    assert lr.restore_labels(_png(scene), [{"image": _product(_label())[0], "box": None}]) is None


def test_label_boxes_are_checked():
    assert lr.valid_box([0.1, 0.2, 0.8, 0.9]) == (0.1, 0.2, 0.8, 0.9)
    assert lr.valid_box([-0.2, 0.1, 1.4, 0.9]) == (0.0, 0.1, 1.0, 0.9)
    assert lr.valid_box([0.5, 0.5, 0.52, 0.9]) is None  # too thin
    assert lr.valid_box(None) is None
    assert lr.valid_box(["a", 1, 2, 3]) is None


def test_the_pipeline_keeps_the_image_when_put_back_finds_nothing():
    from app.agents.social_media_manager.services.image_content_service import ImageContentService

    buf = io.BytesIO()
    Image.new("RGB", (100, 100), (10, 120, 200)).save(buf, format="PNG")
    url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()

    async def run():
        box = asyncio.get_running_loop().create_future()
        box.set_result((0.1, 0.1, 0.9, 0.9))
        products = [{"image": _product(_label())[0], "box": box, "name": "x"}]
        return await ImageContentService._put_back_labels({"success": True, "url": url}, products)

    assert asyncio.run(run())["url"] == url


def test_the_pipeline_survives_a_failed_label_search():
    from app.agents.social_media_manager.services.image_content_service import ImageContentService

    async def run():
        box = asyncio.get_running_loop().create_future()
        box.set_exception(RuntimeError("vision down"))
        resp = {"success": True, "url": "data:image/png;base64,AA"}
        return await ImageContentService._put_back_labels(resp, [{"image": None, "box": box}])

    assert asyncio.run(run())["url"] == "data:image/png;base64,AA"
