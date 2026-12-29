"""Semantic matching for the catalog, so Jane can suggest same-purpose products even when the
words differ: "Regex cream" finds the shop's other creams, "something for dry skin" finds the ones
that fit. A cheap embedding per item (its name, category, description, sales notes and its options)
is built from the house model (text-embedding-3-small) and cached on the item, keyed by a
fingerprint of that text so it is recomputed only when the product actually changes.

Best-effort and lazy: embeddings are filled in the first time matching needs them (so existing
products backfill themselves, with no slowdown when a vendor saves a product), and an item with no
embedding simply falls back to the lexical match it always had — semantics never replace the keyword
match, they add to it.
"""
from __future__ import annotations

import hashlib
from typing import Optional

from app.agents.catalog.models import ITEMS, VARIANTS
from app.agents.market_intelligence.listening.embeddings import cosine_similarity, embed_text

# Below this cosine similarity two products aren't really the same purpose, so a suggestion would be
# noise. text-embedding-3-small puts genuinely related retail items (two face creams, two ankara
# dresses) comfortably above this; unrelated ones (a cream vs a phone charger) fall well under it.
SIMILAR_ENOUGH = 0.30


def item_text(item: dict, variants: Optional[list[dict]] = None) -> str:
    """The words that describe what a product is and is for, for the embedding. Option names and
    their attributes (size, shade, scent) are part of what it is, so they go in too."""
    parts = [item.get("name", ""), item.get("category", ""), item.get("description", ""),
             item.get("sales_notes", "")]
    parts += list(item.get("tags") or [])
    parts += [f"{k}: {val}" for k, val in (item.get("attributes") or {}).items()]
    for v in variants or []:
        parts.append(v.get("name", ""))
        parts += [f"{k}: {val}" for k, val in (v.get("attributes") or {}).items()]
    return "\n".join(p.strip() for p in parts if p and p.strip())[:4000]


def _fingerprint(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


async def _variants_by_item(db, business_id: str, item_ids: list[str]) -> dict[str, list[dict]]:
    by_item: dict[str, list[dict]] = {}
    if not item_ids:
        return by_item
    for v in await db[VARIANTS].find({"business_id": business_id, "item_id": {"$in": item_ids},
                                      "status": "active"}).to_list(8000):
        by_item.setdefault(v["item_id"], []).append(v)
    return by_item


async def ensure_for(db, business_id: str, items: list[dict]) -> dict[str, list[float]]:
    """Make sure every item has a current embedding, computing and caching the ones that are missing
    or out of date (their describing text changed). Returns item_id -> vector for those that have one.
    A failed embed is skipped, not retried in a loop: that item just has no vector this time."""
    by_item = await _variants_by_item(db, business_id, [i["_id"] for i in items])
    out: dict[str, list[float]] = {}
    for item in items:
        text = item_text(item, by_item.get(item["_id"]))
        if not text:
            continue
        fp = _fingerprint(text)
        if item.get("embed_fp") == fp and item.get("embedding"):
            out[item["_id"]] = item["embedding"]
            continue
        vec = await embed_text(text)
        if not vec:
            continue
        await db[ITEMS].update_one({"_id": item["_id"], "business_id": business_id},
                                   {"$set": {"embedding": vec, "embed_fp": fp}})
        item["embedding"], item["embed_fp"] = vec, fp
        out[item["_id"]] = vec
    return out


async def _active_items(db, business_id: str) -> list[dict]:
    return await db[ITEMS].find({"business_id": business_id, "status": "active"}).to_list(800)


async def rank_by_query(db, business_id: str, query: str, limit: int = 8,
                        threshold: float = SIMILAR_ENOUGH) -> list[tuple[float, dict]]:
    """Active items ranked by how close they are in meaning to what the customer asked for. Empty
    when the query can't be embedded (so the caller keeps its lexical match), never an error."""
    query = (query or "").strip()
    if not query:
        return []
    qvec = await embed_text(query)
    if not qvec:
        return []
    items = await _active_items(db, business_id)
    vectors = await ensure_for(db, business_id, items)
    scored: list[tuple[float, dict]] = []
    for item in items:
        sim = cosine_similarity(qvec, vectors.get(item["_id"]))
        if sim is not None and sim >= threshold:
            scored.append((sim, item))
    scored.sort(key=lambda p: -p[0])
    return scored[:limit]


async def same_purpose(db, business_id: str, item: dict, limit: int = 4,
                       threshold: float = SIMILAR_ENOUGH) -> list[tuple[float, dict]]:
    """Other active items that serve the same purpose as `item`, closest first. Same category is
    preferred (a small boost) but not required, so a cream matched to a cream in a differently named
    category still shows. The item itself is never returned."""
    items = [i for i in await _active_items(db, business_id) if i["_id"] != item["_id"]]
    if not items:
        return []
    vectors = await ensure_for(db, business_id, items + [item])
    base = vectors.get(item["_id"])
    if not base:
        return []
    cat = (item.get("category") or "").strip().lower()
    scored: list[tuple[float, dict]] = []
    for other in items:
        sim = cosine_similarity(base, vectors.get(other["_id"]))
        if sim is None or sim < threshold:
            continue
        same_cat = cat and (other.get("category") or "").strip().lower() == cat
        scored.append((sim + (0.05 if same_cat else 0.0), other))
    scored.sort(key=lambda p: -p[0])
    return scored[:limit]
