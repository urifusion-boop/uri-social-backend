"""Uri's own cut on a checkout sale — set from the admin panel, never hard-coded.

One active document (``checkout_fee_config`` / ``_id="active"``) holds a **banded** tier table: each tier has an
upper bound on the item subtotal and the rate to charge the WHOLE order when its items fall in that band, with an
optional cap, floor and flat add-on. Exactly one tier is the catch-all (``up_to=None``), covering everything above
the highest bound.

The payment company's own fee (Paystack, Squad …) is NOT configured here — that stays in each provider file
(``Provider.FEE``). This module governs only what **Uri** keeps.

Money is in **kobo**; rates are in **basis points** (100 bp = 1%). An order freezes a snapshot of this table at
creation (see ``fee.rule`` / ``orders.service._fee_rule``), so a later change here never moves an existing order.
"""
from __future__ import annotations

import time
from typing import Any, Optional

COLLECTION = "checkout_fee_config"
ACTIVE_ID = "active"

# Fallback when no document has been saved yet: the rate the checkout used before this panel existed
# (2% of the item subtotal, capped at N2,000). Saving any config in the admin replaces it.
DEFAULT: dict = {
    "enabled": True,
    "mode": "banded",
    "basis": "item_subtotal",
    "tiers": [
        {"up_to": None, "bp": 200, "cap": 200_000, "min": 0, "flat": 0},
    ],
}

_MAX_TIERS = 12
_cache: dict = {"at": 0.0, "doc": None}
_TTL = 20.0  # seconds; a save clears it at once, so the panel feels instant


# ── normalise / validate ──────────────────────────────────────────────────────
def _int(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _tier(raw: dict) -> dict:
    up = raw.get("up_to", None)
    return {
        "up_to": None if up in (None, "", 0) else max(1, _int(up)),
        "bp": max(0, _int(raw.get("bp", 0))),
        "cap": max(0, _int(raw.get("cap", 0))),      # 0 = no cap
        "min": max(0, _int(raw.get("min", 0))),
        "flat": max(0, _int(raw.get("flat", 0))),
    }


# The payment company's own fee shape (bp, flat, flat_from, most — see base.cost). Normally it comes from the
# active provider's file (Provider.FEE), but the admin can override it here when the company changes its rate,
# so nobody waits on a deploy. ``{}`` means "no override — use the provider's own rate".
_PROCESSOR_KEYS = ("bp", "flat", "flat_from", "most")


def _processor(raw: Optional[dict]) -> dict:
    """An admin override of the payment company's fee shape, or ``{}`` when none is set. An override is 'set'
    only when the submitted object actually carries one of the shape keys, so a missing/empty object never
    pins the rate (the provider's own rate keeps flowing through)."""
    if not isinstance(raw, dict) or not any(k in raw for k in _PROCESSOR_KEYS):
        return {}
    return {k: max(0, _int(raw.get(k, 0))) for k in _PROCESSOR_KEYS}


def effective_processor(cfg: Optional[dict], provider_default: Optional[dict]) -> dict:
    """The payment company's fee shape actually in force: the admin override if one is saved, otherwise the
    provider's own rate from its file. One place decides it, so the admin panel, the order it freezes, and the
    live charge all agree."""
    cfg = cfg or {}
    override = _processor(cfg.get("processor"))
    return override if override else dict(provider_default or {})


def normalize(doc: Optional[dict]) -> dict:
    """A safe, sorted, catch-all-terminated config. Never raises — used on every read."""
    doc = dict(doc or {})
    tiers = [_tier(t) for t in (doc.get("tiers") or []) if isinstance(t, dict)]
    bounded = sorted((t for t in tiers if t["up_to"] is not None), key=lambda t: t["up_to"])
    catch = [t for t in tiers if t["up_to"] is None]
    # Always exactly one catch-all at the end; if the saved doc somehow lost it, reuse the last
    # bounded tier's rate (or the default) so there is never a gap above the top band.
    if catch:
        tail = catch[0]
    elif bounded:
        tail = {**bounded[-1], "up_to": None}
    else:
        tail = dict(DEFAULT["tiers"][0])
    out_tiers = bounded + [tail]
    return {
        "enabled": bool(doc.get("enabled", True)),
        "mode": "banded",
        "basis": "item_subtotal",
        "tiers": out_tiers,
        "processor": _processor(doc.get("processor")),
        "updated_by": doc.get("updated_by", ""),
        "updated_at": doc.get("updated_at"),
        "note": str(doc.get("note") or "")[:500],
    }


def validate(body: dict) -> dict:
    """Check an admin submission and return a clean doc to store. Raises ``ValueError`` on anything wrong,
    so a bad config is never saved."""
    if not isinstance(body, dict):
        raise ValueError("Config must be an object.")
    raw_tiers = body.get("tiers")
    if not isinstance(raw_tiers, list) or not raw_tiers:
        raise ValueError("Add at least one tier.")
    if len(raw_tiers) > _MAX_TIERS:
        raise ValueError(f"At most {_MAX_TIERS} tiers.")
    tiers = [_tier(t) for t in raw_tiers]
    bounded = [t for t in tiers if t["up_to"] is not None]
    catch = [t for t in tiers if t["up_to"] is None]
    if len(catch) != 1:
        raise ValueError("Exactly one tier must be the top band (no upper limit).")
    bounds = sorted(t["up_to"] for t in bounded)
    if len(set(bounds)) != len(bounds):
        raise ValueError("Two tiers have the same upper limit.")
    for t in tiers:
        if not (0 <= t["bp"] <= 10_000):
            raise ValueError("Each rate must be between 0% and 100%.")
        if t["cap"] and t["min"] and t["min"] > t["cap"]:
            raise ValueError("A tier's minimum fee can't be more than its maximum (cap).")
    processor = _processor(body.get("processor"))
    if processor and not (0 <= processor["bp"] <= 10_000):
        raise ValueError("The payment company's rate must be between 0% and 100%.")
    return {
        "enabled": bool(body.get("enabled", True)),
        "mode": "banded",
        "basis": "item_subtotal",
        "tiers": sorted(bounded, key=lambda t: t["up_to"]) + catch,
        "processor": processor,
        "note": str(body.get("note") or "")[:500],
    }


# ── read / write ──────────────────────────────────────────────────────────────
async def load(db) -> dict:
    """The active config, normalised, cached briefly. Falls back to DEFAULT when nothing is saved yet."""
    now = time.time()
    if _cache["doc"] is not None and now - _cache["at"] < _TTL:
        return _cache["doc"]
    doc = None
    try:
        doc = await db[COLLECTION].find_one({"_id": ACTIVE_ID})
    except Exception as e:
        print(f"[fee_config] load failed, using default: {e}", flush=True)
    cfg = normalize(doc or DEFAULT)
    _cache.update(at=now, doc=cfg)
    return cfg


def clear_cache() -> None:
    _cache.update(at=0.0, doc=None)


async def save(db, body: dict, actor: str) -> dict:
    """Validate and store a new config. Returns the freshly normalised doc."""
    from datetime import datetime, timezone
    clean = validate(body)
    clean["updated_by"] = (actor or "")[:200]
    clean["updated_at"] = datetime.now(timezone.utc)
    await db[COLLECTION].update_one({"_id": ACTIVE_ID}, {"$set": clean}, upsert=True)
    clear_cache()
    return await load(db)


# ── the frozen snapshot an order keeps, and the resolver ──────────────────────
def snapshot(cfg: dict, uri_on: bool) -> dict:
    """The part of the config an order freezes at creation. ``uri_on`` is whether Uri bills a commission at
    all right now (checkout.fees.since()); combined with the config's own enable switch."""
    cfg = normalize(cfg)
    return {
        "uri": bool(uri_on and cfg["enabled"]),
        "mode": cfg["mode"],
        "basis": cfg["basis"],
        "tiers": cfg["tiers"],
    }


def _band(items_kobo: int, tiers: list) -> dict:
    """The banded tier whose range covers this item subtotal (lower bound inclusive)."""
    for t in tiers:
        if t.get("up_to") is None or items_kobo <= t["up_to"]:
            return t
    return tiers[-1] if tiers else dict(DEFAULT["tiers"][0])


def cut(items_kobo: int, snap: Optional[dict]) -> int:
    """Uri's fee in kobo on an item subtotal of ``items_kobo``, using a frozen order snapshot (banded)."""
    if not snap or not snap.get("uri") or items_kobo <= 0:
        return 0
    t = _band(items_kobo, snap.get("tiers") or [])
    fee = items_kobo * int(t.get("bp", 0)) // 10_000 + int(t.get("flat", 0))
    cap = int(t.get("cap", 0))
    if cap:
        fee = min(fee, cap)
    fee = max(fee, int(t.get("min", 0)))
    if cap:
        fee = min(fee, cap)
    return max(0, fee)
