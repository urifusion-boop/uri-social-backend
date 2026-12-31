"""
Admin-only read endpoints over the ai_usage audit log.

- GET /api/admin/ai-usage/summary?days=30
    Totals plus breakdowns by model, feature, user, kind and day.
- GET /api/admin/ai-usage/recent?limit=100&feature=&user=&kind=
    The most recent individual calls, for the live table.

Everything is gated by the same verify_admin dependency the rest of the admin
area uses, and only ever reads.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.ai_usage import COLLECTION
from app.database import get_db
from app.routers.admin_router import verify_admin

router = APIRouter(prefix="/api/admin/ai-usage", tags=["Admin"])


# The team is in Nigeria (West Africa Time, UTC+1, no daylight saving), so "today" and the daily
# buckets must follow the Lagos calendar day, not UTC — otherwise everything reads an hour off and
# "today" starts at the wrong moment.
WAT = timezone(timedelta(hours=1))


def _since(days: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=max(1, min(days, 180)))


def _window(days: int, today: bool) -> datetime:
    """Start of the reporting window as a UTC instant. today=True → since 00:00 **West Africa Time**
    today (the start of the Nigerian day); otherwise the last `days` days."""
    if today:
        now_wat = datetime.now(WAT)
        return now_wat.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    return _since(days)


def _fill_days(rows: list[dict], start: datetime) -> list[dict]:
    """Return one entry per calendar day (West Africa Time) from `start` to today, zero where there
    was no spend — so the chart spans the whole range instead of collapsing a few busy days into one slab."""
    have = {r.get("_id"): r for r in rows}
    out: list[dict] = []
    d = start.astimezone(WAT).date()
    end = datetime.now(WAT).date()
    while d <= end:
        key = d.strftime("%Y-%m-%d")
        r = have.get(key) or {}
        out.append({"day": key, "calls": r.get("calls", 0), "cost": round(r.get("cost", 0) or 0, 4)})
        d += timedelta(days=1)
    return out


def _hours_to_wat_days(hour_rows: list[dict]) -> list[dict]:
    """Fold UTC-hour buckets ("%Y-%m-%dT%H") into West-Africa-Time calendar days, so the daily chart
    lines up with the Nigerian day without relying on Mongo's timezone-aware date formatting."""
    days: dict[str, dict] = {}
    for r in hour_rows:
        hid = r.get("_id") or ""
        try:
            dt_utc = datetime.strptime(hid, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            continue
        key = dt_utc.astimezone(WAT).strftime("%Y-%m-%d")
        d = days.setdefault(key, {"_id": key, "calls": 0, "cost": 0.0})
        d["calls"] += r.get("calls", 0)
        d["cost"] += r.get("cost", 0) or 0
    return [days[k] for k in sorted(days)]


async def _agg(db, pipeline):
    return await db[COLLECTION].aggregate(pipeline).to_list(length=1000)


@router.get("/summary")
async def summary(
    days: int = Query(30, ge=1, le=180),
    today: bool = Query(False),
    _admin: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    start = _window(days, today)
    match = {"$match": {"at": {"$gte": start}}}

    totals_p = [match, {"$group": {
        "_id": None,
        "calls": {"$sum": 1},
        "cost": {"$sum": "$estimated_cost_usd"},
        "input_tokens": {"$sum": "$input_tokens"},
        "output_tokens": {"$sum": "$output_tokens"},
        "images": {"$sum": "$image_count"},
        "errors": {"$sum": {"$cond": [{"$eq": ["$ok", False]}, 1, 0]}},
    }}]

    def grouped(field, limit=25):
        return [match, {"$group": {
            "_id": f"${field}",
            "calls": {"$sum": 1},
            "cost": {"$sum": "$estimated_cost_usd"},
            "input_tokens": {"$sum": "$input_tokens"},
            "output_tokens": {"$sum": "$output_tokens"},
            "images": {"$sum": "$image_count"},
        }}, {"$sort": {"cost": -1, "calls": -1}}, {"$limit": limit}]

    # Group by UTC hour, then fold hours into West-Africa-Time calendar days in Python. ($dateToString's
    # own `timezone` option is the natural way, but the test's Mongo mock doesn't implement it, so we keep
    # the pipeline timezone-free and shift in code.)
    by_hour_p = [match, {"$group": {
        "_id": {"$dateToString": {"format": "%Y-%m-%dT%H", "date": "$at"}},
        "calls": {"$sum": 1},
        "cost": {"$sum": "$estimated_cost_usd"},
    }}, {"$sort": {"_id": 1}}]

    totals, by_model, by_feature, by_user, by_kind, by_hour = await asyncio.gather(
        _agg(db, totals_p),
        _agg(db, grouped("model")),
        _agg(db, grouped("feature")),
        _agg(db, grouped("user_email")),
        _agg(db, grouped("kind", limit=10)),
        _agg(db, by_hour_p),
    )
    by_day = _hours_to_wat_days(by_hour)

    t = (totals or [{}])[0]

    def rows(docs):
        return [{
            "name": (d.get("_id") if d.get("_id") not in (None, "") else "unknown"),
            "calls": d.get("calls", 0),
            "cost": round(d.get("cost", 0) or 0, 4),
            "input_tokens": d.get("input_tokens", 0),
            "output_tokens": d.get("output_tokens", 0),
            "images": d.get("images", 0),
        } for d in docs]

    return {
        "days": days,
        "today": today,
        "totals": {
            "calls": t.get("calls", 0),
            "cost": round(t.get("cost", 0) or 0, 4),
            "input_tokens": t.get("input_tokens", 0),
            "output_tokens": t.get("output_tokens", 0),
            "images": t.get("images", 0),
            "errors": t.get("errors", 0),
        },
        "by_model": rows(by_model),
        "by_feature": rows(by_feature),
        "by_user": rows(by_user),
        "by_kind": rows(by_kind),
        "by_day": _fill_days(by_day, start),
        "note": "Cost is an estimate from token counts and a local price table, "
                "not an exact bill. Tokens are exact; image/audio are approximate.",
    }


@router.get("/recent")
async def recent(
    limit: int = Query(100, ge=1, le=500),
    feature: str | None = None,
    user: str | None = None,
    kind: str | None = None,
    days: int = Query(30, ge=1, le=180),
    today: bool = Query(False),
    _admin: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    q: dict = {"at": {"$gte": _window(days, today)}}
    if feature:
        q["feature"] = feature
    if user:
        q["user_email"] = user
    if kind:
        q["kind"] = kind
    docs = await db[COLLECTION].find(q, {
        "at": 1, "feature": 1, "user_email": 1, "workspace_id": 1, "model": 1,
        "kind": 1, "input_tokens": 1, "output_tokens": 1, "image_count": 1,
        "estimated_cost_usd": 1, "latency_ms": 1, "ok": 1, "key_label": 1,
    }).sort("at", -1).limit(limit).to_list(length=limit)
    names = await _business_names(
        db, {d.get("workspace_id") for d in docs
             if not d.get("user_email") and d.get("workspace_id")})
    for d in docs:
        d["id"] = str(d.pop("_id"))
        at = d.get("at")
        d["at"] = at.isoformat() if hasattr(at, "isoformat") else at
        d["actor"], d["actor_kind"] = _actor(d, names)
    return {"items": docs, "count": len(docs)}


def _actor(doc: dict, names: dict) -> tuple[str, str]:
    """A human 'who' for a row: the signed-in user, else the business whose automated
    (webhook-driven) chat made the call, else a plain automated/background label."""
    if doc.get("user_email"):
        return doc["user_email"], "user"
    ws = doc.get("workspace_id")
    if ws:
        return names.get(ws) or "Business", "business"
    return "Automated", "system"


async def _business_names(db, ws_ids: set) -> dict:
    """Map each workspace id to its shop name (brand_profiles.brand_name). Best-effort."""
    names: dict[str, str] = {}
    ws_ids = {w for w in ws_ids if w}
    if not ws_ids:
        return names
    direct = [w for w in ws_ids if not str(w).startswith("brnd_personal_")]
    personal = {str(w)[len("brnd_personal_"):]: w for w in ws_ids
                if str(w).startswith("brnd_personal_")}
    try:
        if direct:
            async for p in db["brand_profiles"].find(
                    {"brand_id": {"$in": direct}}, {"brand_id": 1, "brand_name": 1}):
                if p.get("brand_name"):
                    names[p["brand_id"]] = p["brand_name"]
        if personal:
            async for p in db["brand_profiles"].find(
                    {"user_id": {"$in": list(personal.keys())}}, {"user_id": 1, "brand_name": 1}):
                ws = personal.get(p.get("user_id"))
                if ws and p.get("brand_name"):
                    names[ws] = p["brand_name"]
    except Exception:
        pass
    return names


@router.get("/openai-costs")
async def openai_costs(
    days: int = Query(30, ge=1, le=180),
    _admin: dict = Depends(verify_admin),
):
    """Billed OpenAI spend across every project, straight from OpenAI's Costs API
    (needs an org admin key). This is the authoritative cross-product money view —
    uri-social features, Shiplog, everything — to sit next to our own audit log."""
    from app.core.openai_costs import fetch_costs
    return await fetch_costs(days)
