"""Admin-only panel for Uri's checkout commission — the tiered rate the CEO sets, replacing the old hard-coded 2%.

- GET  /api/admin/checkout-fees           the active config (in naira / %), the payment provider's own fixed fee,
                                           and the pre-panel default, for reference.
- PUT  /api/admin/checkout-fees           save a new config (validated).
- GET  /api/admin/checkout-fees/preview   a worked example for one order amount: what Uri keeps, what the
                                           payment company takes, and what the shop receives.

The payment company's own fee (Paystack 1.5% …) comes from the provider file by default, but the admin can
override it here (``config.processor``) for when the company changes its rate, so nobody waits on a deploy. This
panel governs Uri's cut and that override. All money crosses the wire in naira; basis points and kobo stay inside.
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.agents.checkout.payments import fee, fee_config
from app.database import get_db
from app.routers.admin_router import verify_admin

router = APIRouter(prefix="/api/admin/checkout-fees", tags=["Admin"])


def _naira(kobo: int) -> float:
    return round((kobo or 0) / 100, 2)


def _kobo(naira: Any) -> int:
    try:
        return max(0, round(float(naira) * 100))
    except (TypeError, ValueError):
        return 0


def _tier_out(t: dict) -> dict:
    return {
        "up_to_naira": None if t.get("up_to") is None else _naira(t["up_to"]),
        "percent": round(int(t.get("bp", 0)) / 100, 4),
        "cap_naira": _naira(t.get("cap", 0)),
        "min_naira": _naira(t.get("min", 0)),
        "flat_naira": _naira(t.get("flat", 0)),
    }


def _tier_in(t: dict) -> dict:
    up = t.get("up_to_naira", None)
    pct = t.get("percent", 0)
    try:
        bp = max(0, round(float(pct) * 100))
    except (TypeError, ValueError):
        bp = 0
    return {
        "up_to": None if up in (None, "", 0) else _kobo(up),
        "bp": bp,
        "cap": _kobo(t.get("cap_naira", 0)),
        "min": _kobo(t.get("min_naira", 0)),
        "flat": _kobo(t.get("flat_naira", 0)),
    }


def _shape_out(shape: dict) -> dict:
    shape = shape or {}
    return {
        "percent": round(int(shape.get("bp", 0)) / 100, 4),
        "flat_naira": _naira(shape.get("flat", 0)),
        "flat_from_naira": _naira(shape.get("flat_from", 0)),
        "cap_naira": _naira(shape.get("most", 0)),
    }


async def _provider_fee(cfg: dict) -> dict:
    """The payment company's fee **in force** for new orders: the admin's saved override if there is one, else
    the provider's own rate from its file. Carries both so the panel can show the current rate, say whether it
    is a custom override, and offer a one-click reset back to the provider's standard rate."""
    from app.agents.checkout.payments import accounts
    try:
        company = await accounts.provider()
    except Exception:
        company = None
    file_shape = getattr(company, "FEE", {}) if company else {}
    override = fee_config._processor((cfg or {}).get("processor"))
    effective = fee_config.effective_processor(cfg, file_shape)
    return {
        "name": getattr(company, "name", "") if company else "",
        "available": company is not None,
        "overridden": bool(override),
        **_shape_out(effective),
        "shape": effective,
        "provider_default": _shape_out(file_shape),   # the company's own rate, for "reset to standard"
    }


def _view(cfg: dict, provider: dict) -> dict:
    return {
        "config": {
            "enabled": cfg["enabled"],
            "mode": cfg["mode"],
            "basis": cfg["basis"],
            "tiers": [_tier_out(t) for t in cfg["tiers"]],
            # The saved payment-company override in naira/%, or null when none is set (provider's own rate is used).
            "processor": _shape_out(cfg["processor"]) if cfg.get("processor") else None,
            "note": cfg.get("note", ""),
            "updated_by": cfg.get("updated_by", ""),
            "updated_at": cfg["updated_at"].isoformat() if hasattr(cfg.get("updated_at"), "isoformat") else cfg.get("updated_at"),
        },
        "provider": provider,
        "default_percent": fee.PERCENT,
        "default_cap_naira": _naira(fee.MOST),
    }


def _processor_in(body: dict) -> dict:
    """Read a payment-company override from the admin body (naira/%), as a fee shape in kobo/bp. An absent or
    null ``processor`` means 'no override' and clears any earlier one."""
    p = body.get("processor")
    if not isinstance(p, dict):
        return {}
    pct = p.get("percent", 0)
    try:
        bp = max(0, round(float(pct) * 100))
    except (TypeError, ValueError):
        bp = 0
    return {
        "bp": bp,
        "flat": _kobo(p.get("flat_naira", 0)),
        "flat_from": _kobo(p.get("flat_from_naira", 0)),
        "most": _kobo(p.get("cap_naira", 0)),
    }


@router.get("")
async def get_fees(_admin: dict = Depends(verify_admin), db: AsyncIOMotorDatabase = Depends(get_db)):
    cfg = await fee_config.load(db)
    return _view(cfg, await _provider_fee(cfg))


@router.put("")
async def put_fees(body: dict, admin: dict = Depends(verify_admin), db: AsyncIOMotorDatabase = Depends(get_db)):
    actor = ((admin or {}).get("claims") or {}).get("email", "")
    try:
        clean = {
            "enabled": bool(body.get("enabled", True)),
            "tiers": [_tier_in(t) for t in (body.get("tiers") or [])],
            "processor": _processor_in(body),
            "note": body.get("note", ""),
        }
        cfg = await fee_config.save(db, clean, actor)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _view(cfg, await _provider_fee(cfg))


@router.get("/preview")
async def preview(
    amount_naira: float = Query(..., ge=0, description="Item subtotal of the sample order, in naira"),
    _admin: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """One worked example at the live config: the Processing fee a customer is charged on a sale of `amount_naira`
    in goods (no delivery, no tax) — Uri's cut plus the payment company's headline rate, both on the goods, exactly as
    the checkout charges it (see payments.fee.payment_fee)."""
    cfg = await fee_config.load(db)
    provider = await _provider_fee(cfg)
    items = _kobo(amount_naira)
    snap = fee_config.snapshot(cfg, uri_on=True)
    order_rule = fee.rule(on=True, uri=True, provider_fee=provider["shape"], cfg=cfg)
    uri = fee_config.cut(items, snap)
    processing = fee.payment_fee(items, items, order_rule)          # the exact customer-facing fee
    shape = provider["shape"] or {}
    bp, most = int(shape.get("bp", 0)), int(shape.get("most", 0))
    company = min(items * bp // 10_000, most) if most else items * bp // 10_000   # the company's part of that fee
    band = fee_config._band(items, snap["tiers"]) if items > 0 else {}
    return {
        "amount_naira": _naira(items),
        "processing_fee_naira": _naira(processing),
        "fee_percent_effective": round(processing / items * 100, 3) if items else 0,
        "uri_fee_naira": _naira(uri),
        "uri_band_percent": round(int(band.get("bp", 0)) / 100, 4) if band else 0,
        "provider_fee_naira": _naira(company),
        "provider_name": provider["name"],
        "customer_pays_naira": _naira(items + processing),
    }
