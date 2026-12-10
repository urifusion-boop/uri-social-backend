"""The steps that keep a customer's real product and label right, shared by every image route.

A grid upload is split into its products and only the ones this post names are used; each
label is read and checked; and the label's place is looked up so the real one can be laid
back over the drawn one afterwards (ImageContentService._put_back_labels).

These steps used to live inside the standard image route only, so a brand with its own
style guide (custom_visual_guide_v2_service) got none of them: the whole grid went in as
one picture, and the label text was whatever the model drew.
"""
from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List

IGNORE_PHOTO_SURROUNDINGS = (
    "\nUse only the product from the reference image: ignore its photo background "
    "and any phone-screen buttons or icons in it (a back arrow, a 'Done' button).")


@dataclass
class ProductLabelSteps:
    reference_image: str                                        # the one reference to draw from
    reference_images: List[str] = field(default_factory=list)   # one per product, when there are several
    preservation_block: str = ""
    # {"image", "name", "box"}, box being an awaitable found while the image is made.
    label_products: List[dict] = field(default_factory=list)
    names: List[str] = field(default_factory=list)              # product names; empty for a plain photo
    specs: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def has_label(self) -> bool:
        return any(label_lines(s) for s in self.specs)


def label_lines(spec: Dict[str, Any]) -> List[str]:
    label = (spec or {}).get("label") or {}
    if not label.get("present"):
        return []
    return [str(t).strip() for t in label.get("text_lines") or []
            if t and str(t).strip() and str(t).strip().lower() != "null"]


async def read_products(upload: str, cutout: str, post_text: str, context: str) -> ProductLabelSteps:
    """upload: the picture as the customer sent it. cutout: the same with its background removed."""
    from app.agents.social_media_manager.services.product_analysis_service import ProductAnalysisService
    from app.agents.social_media_manager.services.product_references import (
        enlarge_for_reading, products_for_post, to_data_url)

    out = ProductLabelSteps(reference_image=cutout)

    # A grid upload (several products, often a phone screenshot) is split into its products,
    # and only the ones this post or slide names are used, each as its own clear reference.
    # A plain photo comes back as one.
    picked = await products_for_post(upload, post_text, context)
    from_grid = bool(picked) and bool(picked[0]["name"])
    if from_grid:
        out.names = [p["name"] for p in picked]
    if picked and os.getenv("LABEL_PUTBACK", "1") != "0":
        from app.agents.social_media_manager.services.label_restore import label_box
        loop = asyncio.get_running_loop()
        for p in picked:
            big = enlarge_for_reading(p["image"])
            out.label_products.append({
                "image": big, "name": p["name"],
                # Found while the image is being made.
                "box": loop.run_in_executor(None, label_box, big),
            })

    if len(picked) >= 2:
        out.reference_images = [to_data_url(enlarge_for_reading(p["image"])) for p in picked]
        out.specs = list(await asyncio.gather(*[
            ProductAnalysisService.analyze_product_forensically(u) for u in out.reference_images]))
        listing = "\n".join(f"  {i + 1}. {p['name']}" for i, p in enumerate(picked))
        n = len(picked)
        out.preservation_block = (
            "=== THE PRODUCTS IN THIS IMAGE ===\n"
            f"You are given {n} reference images, one per product, in this order:\n"
            f"{listing}\n"
            f"Show ALL {n} products in the scene, each EXACTLY as it looks in its own "
            "reference image: the same pack or bottle, label design, logo, artwork, colours and "
            "every line of text. Do not merge them, invent packaging, leave any out, or add "
            "products that are not listed.\n"
            "Use only the product from each reference: ignore its photo background and any "
            "phone-screen buttons or icons in it (a back arrow, a 'Done' button).\n"
            "Every label faces the camera and is fully visible and readable: not hidden behind "
            "another product, hands, food or text.\n\n"
            + "\n\n".join(
                ProductAnalysisService.build_preservation_block(
                    spec, heading=f"PRODUCT {i + 1} OF {n}: {p['name']} (reference image {i + 1})")
                for i, (spec, p) in enumerate(zip(out.specs, picked)))
        )
        return out

    if from_grid:
        # One product from a grid: its own enlarged picture, not the whole grid.
        out.reference_image = to_data_url(enlarge_for_reading(picked[0]["image"]))
    spec = await ProductAnalysisService.analyze_product_forensically(out.reference_image)
    out.specs = [spec]
    out.preservation_block = ProductAnalysisService.build_preservation_block(spec)
    if from_grid:
        out.preservation_block += IGNORE_PHOTO_SURROUNDINGS
    return out


def drawn_label_block(steps: ProductLabelSteps) -> str:
    """For a hand-drawn or illustrated look: the product is drawn in that style like the rest of
    the image, but what is printed on it stays the customer's."""
    parts = ["=== THE PRODUCT AND ITS LABEL ==="]
    several = len(steps.reference_images) > 1
    if several:
        parts.append(
            f"You are given {len(steps.reference_images)} reference images, one per product. Show ALL of them, "
            "none merged, left out or invented.")
    parts.append(
        "Draw each product in this image's own style, keeping its real shape, colours, logo and label "
        "layout. Every word and number on the label is copied exactly as listed here, and the label faces "
        "the viewer, uncovered and readable.")
    for i, spec in enumerate(steps.specs):
        name = steps.names[i] if i < len(steps.names) else (spec or {}).get("product_type") or "the product"
        lines = label_lines(spec)
        head = f"{name} (reference image {i + 1})" if several else name
        parts.append(head + (":\n" + "\n".join(f'  "{t}"' for t in lines) if lines else ": no text on it; add none"))
    if steps.names:
        parts.append(IGNORE_PHOTO_SURROUNDINGS.strip())
    return "\n".join(parts)
