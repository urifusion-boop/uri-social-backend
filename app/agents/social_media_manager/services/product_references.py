"""The products a post needs, cut out of the customer's upload, each as its own reference.

Customers often upload a phone screenshot of a product grid rather than one product photo.
Sent to the image model as it is, every product in it is small, the phone's buttons come
along, and products the post never mentions are in it too. The model then redraws the
labels from a blurry glimpse and gets them wrong (Macariusville, 7 Dec 2026: a 4-product
screenshot, a Tamarind label redrawn plain with the wrong phone number).

Here the upload is split into its grid cells, a vision model names what each cell holds and
says which of them this post (or carousel slide) is about, and each chosen product comes
back as its own enlarged picture. The image model then gets one clear reference per product.
"""
from __future__ import annotations

import base64
import io
import json
import re
from typing import List, Optional

import numpy as np
from PIL import Image

# A row or column whose pixels barely vary across the whole image is a gap between grid
# cells (or an empty margin). Real photo rows always vary more than this.
_GUTTER_STD = 6.0
# A cell must be at least this share of the image on each side, so a thin strip of
# background between two gutters isn't taken for a product.
_MIN_CELL_SHARE = 0.12
_MIN_CELL_PX = 80
# A cell this flat holds nothing (an empty margin or a black bar).
_EMPTY_STD = 12.0
MAX_PRODUCTS = 4


def vision_models() -> tuple:
    """(reader, checker, reasoning effort) for reading product photos: the shared model tiers
    where this build has them (app.core.ai_models), else the richest model prod uses."""
    try:
        from app.core import ai_models

        return ai_models.WRITER, ai_models.DEEP, ai_models.RICH_EFFORT
    except ImportError:
        return "gpt-5.5", "gpt-5.5", "medium"
# Labels are read and redrawn from these pictures, so small screenshot crops are enlarged.
READ_LONG_SIDE = 1400


def _runs(flags: np.ndarray) -> List[tuple]:
    """(start, stop) of each run of False values: the content between gutters."""
    runs, start = [], None
    for i, gutter in enumerate(flags):
        if not gutter and start is None:
            start = i
        elif gutter and start is not None:
            runs.append((start, i))
            start = None
    if start is not None:
        runs.append((start, len(flags)))
    return runs


def split_grid(img: Image.Image) -> List[Image.Image]:
    """The cells of a grid image, top to bottom and left to right.

    A single photo comes back as one cell (trimmed of any flat margin around it). Empty
    cells, thin strips and flat bars are dropped.
    """
    rgb = img.convert("RGB")
    gray = np.asarray(rgb.convert("L"), dtype=np.float32)
    h, w = gray.shape
    min_h = max(_MIN_CELL_PX, int(_MIN_CELL_SHARE * h))
    min_w = max(_MIN_CELL_PX, int(_MIN_CELL_SHARE * w))

    cells: List[Image.Image] = []
    for y0, y1 in _runs(gray.std(axis=1) < _GUTTER_STD):
        if y1 - y0 < min_h:
            continue
        band = gray[y0:y1]
        for x0, x1 in _runs(band.std(axis=0) < _GUTTER_STD):
            if x1 - x0 < min_w:
                continue
            if float(band[:, x0:x1].std()) < _EMPTY_STD:
                continue
            cells.append(rgb.crop((x0, y0, x1, y1)))
    return cells or [rgb]


def enlarge_for_reading(img: Image.Image, long_side: int = READ_LONG_SIDE) -> Image.Image:
    """Scaled up so its longer side is long_side; never scaled down."""
    scale = long_side / max(img.size)
    if scale <= 1:
        return img
    return img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)


def to_data_url(img: Image.Image, fmt: str = "PNG") -> str:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format=fmt)
    mime = "image/png" if fmt == "PNG" else "image/jpeg"
    return f"data:{mime};base64," + base64.b64encode(buf.getvalue()).decode()


def _sheet(cells: List[Image.Image], cell: int = 420) -> str:
    """The cells side by side, numbered 1..n, as a JPEG data URL for the vision model."""
    from PIL import ImageDraw

    cols = min(len(cells), 3)
    rows = (len(cells) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * cell, rows * cell), "white")
    draw = ImageDraw.Draw(sheet)
    for i, c in enumerate(cells):
        thumb = c.copy()
        thumb.thumbnail((cell - 16, cell - 40))
        x, y = (i % cols) * cell, (i // cols) * cell
        sheet.paste(thumb, (x + (cell - thumb.width) // 2, y + 34))
        draw.rectangle((x + 6, y + 4, x + 40, y + 30), fill="black")
        draw.text((x + 16, y + 9), str(i + 1), fill="white")
    buf = io.BytesIO()
    sheet.save(buf, format="JPEG", quality=88)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def _choose(cells: List[Image.Image], slide_text: str, context: str) -> List[dict]:
    """[{"index", "name"}] for the cells this post shows, in the order the post names them."""
    from app.services.AIService import client

    reader, _checker, effort = vision_models()
    prompt = (
        f"These are {len(cells)} pictures cut from one image a business uploaded, numbered 1 to {len(cells)}.\n\n"
        f"The social media image being made says:\n\"\"\"\n{slide_text.strip()[:900]}\n\"\"\"\n"
        + (f"\nBackground on the wider post (for context only):\n\"\"\"\n{context.strip()[:600]}\n\"\"\"\n" if context else "")
        + "\nFor each picture, name the product it shows (the name printed on its pack or label), "
        "or null if it shows no single whole product.\n"
        f"Then list the pictures of the products THIS image is about: the ones its text names, in the order "
        f"it names them, at most {MAX_PRODUCTS}. Leave out products it doesn't mention. If it names no "
        "product in particular, list the one product it is most about.\n\n"
        'Reply with JSON only: {"pictures": [{"n": 1, "product": "<name or null>"}], "use": [<n>, ...]}'
    )
    resp = client.chat.completions.create(
        model=reader,
        messages=[{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": _sheet(cells), "detail": "high"}},
            {"type": "text", "text": prompt},
        ]}],
        reasoning_effort=effort,
        max_completion_tokens=2400,
    )
    raw = resp.choices[0].message.content or ""
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    data = json.loads(match.group(0)) if match else {}
    names = {int(p.get("n", 0)): (p.get("product") or "") for p in data.get("pictures") or [] if isinstance(p, dict)}
    chosen: List[dict] = []
    for n in data.get("use") or []:
        try:
            n = int(n)
        except (TypeError, ValueError):
            continue
        if 1 <= n <= len(cells) and names.get(n) and all(c["index"] != n - 1 for c in chosen):
            chosen.append({"index": n - 1, "name": names[n]})
    return chosen[:MAX_PRODUCTS]


async def load_image(ref: str) -> Optional[Image.Image]:
    """The reference image (data URL or http URL) as a PIL image, or None."""
    try:
        if ref.startswith("data:"):
            raw = base64.b64decode(ref.split(",", 1)[1])
        else:
            import httpx

            async with httpx.AsyncClient(timeout=20) as c:
                r = await c.get(ref)
                r.raise_for_status()
                raw = r.content
        return Image.open(io.BytesIO(raw)).convert("RGB")
    except Exception as e:
        print(f"⚠️ Could not load the reference image ({e})")
        return None


async def products_for_post(reference: str, slide_text: str, context: str = "") -> List[dict]:
    """[{"image": PIL image, "name": str}] for the products this post shows, cut from the upload.

    An upload that is one product photo comes back as itself. An empty list means the
    upload couldn't be split sensibly; the caller then uses the upload as before.
    """
    import asyncio

    img = await load_image(reference)
    if img is None:
        return []
    cells = await asyncio.get_running_loop().run_in_executor(None, split_grid, img)
    if len(cells) == 1:
        print("🧩 Upload is one picture")
        return [{"image": cells[0], "name": ""}]
    print(f"🧩 Upload is a grid of {len(cells)} pictures")
    try:
        chosen = await asyncio.get_running_loop().run_in_executor(None, _choose, cells, slide_text, context)
    except Exception as e:
        print(f"⚠️ Could not match the upload's products to the post ({e})")
        return []
    for c in chosen:
        print(f"🧩 Using picture {c['index'] + 1}: {c['name']}")
    return [{"image": cells[c["index"]], "name": c["name"]} for c in chosen]
