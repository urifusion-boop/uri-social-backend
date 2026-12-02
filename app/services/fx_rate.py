"""
The live US dollar → naira rate, for pricing plans in dollars.

Plans are priced in naira (SubscriptionService.PLANS). A plan's dollar price is its naira price at
the live rate, rounded to whole dollars, so it follows the market instead of being typed in by hand
(the Nov 2026 pricing update doubled the naira prices and the dollar prices stayed at the old
$12 / $20 / $30 / $60).

Where the rate comes from: ExchangeRate-API's open endpoint (no key, updated once a day), read at most
once a day and kept in `fx_rates`, so a page load never waits on it after the first read of the day.

Guard rails, because a price is what a customer is charged:
- Prices only move when the rate has moved at least REPRICE_THRESHOLD since they last changed, so they
  don't shift by a dollar every other day. `applied_rate` is the rate prices use; `live_rate` is the
  latest reading.
- A reading outside SANE_RANGE, or one that jumps more than SUSPICIOUS_JUMP from the last reading, is
  not used, and the admins are alerted. If the next reading (an hour or more later) confirms the jump,
  it is real (a devaluation) and is accepted.
- If the source is down, the last saved rate stays in use; with no saved rate at all, DEFAULT_NGN_PER_USD.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Optional

import httpx

COLLECTION = "fx_rates"
PAIR = "USD_NGN"
SOURCE = "open.er-api.com"
SOURCE_URL = "https://open.er-api.com/v6/latest/USD"

# Free market feeds track the official rate (₦1,367 on 2026-12-02; CBN ₦1,381), while a dollar in
# Nigeria actually costs more (parallel market ₦1,455–1,477 the same day). Prices use the feed's
# reading plus this margin, so the rate is always above the official one. Stored readings stay as the
# feed gave them; the margin is applied only when prices are worked out.
RATE_MARGIN = 0.07
DEFAULT_NGN_PER_USD = 1550.0  # only before the first successful reading (Jane Ads uses the same figure)
REFRESH_AFTER = timedelta(hours=24)
RETRY_AFTER = timedelta(hours=1)  # after a failed or refused reading
REPRICE_THRESHOLD = 0.04
SUSPICIOUS_JUMP = 0.15
CONFIRM_WITHIN = 0.02  # a second reading this close to a held-back jump confirms it
SANE_RANGE = (300.0, 20000.0)
ALERT_KIND = "fx_rate_unusual"

_lock = asyncio.Lock()


async def fetch_live() -> float:
    """Naira per US dollar right now. Raises on any failure."""
    async with httpx.AsyncClient(timeout=8) as client:
        resp = await client.get(SOURCE_URL)
        resp.raise_for_status()
        data = resp.json()
    if data.get("result") != "success":
        raise ValueError(f"rate source said {data.get('result')!r}")
    rate = float((data.get("rates") or {})["NGN"])
    if rate <= 0:
        raise ValueError(f"rate source gave {rate}")
    return rate


def _moved(a: float, b: float) -> float:
    return abs(a / b - 1)


async def _alert(db, detail: str) -> None:
    try:
        from app.services import platform_alerts
        await platform_alerts.raise_alert(db, kind=ALERT_KIND, title="Unusual dollar exchange rate", detail=detail)
    except Exception as e:  # noqa: BLE001 — an alert never breaks pricing
        print(f"[fx_rate] couldn't raise the alert: {e}", flush=True)


async def refresh(db, now: Optional[datetime] = None) -> dict:
    """Read the live rate and save it under the guard rails above. Returns the stored record."""
    now = now or datetime.utcnow()
    coll = db[COLLECTION]
    doc = await coll.find_one({"pair": PAIR}) or {}
    await coll.update_one({"pair": PAIR}, {"$set": {"last_attempt_at": now}}, upsert=True)
    try:
        rate = await fetch_live()
    except Exception as e:  # noqa: BLE001
        print(f"[fx_rate] couldn't read the live rate, keeping the last one: {e!r}", flush=True)
        return {**doc, "last_attempt_at": now}

    if not SANE_RANGE[0] <= rate <= SANE_RANGE[1]:
        await _alert(db, f"{SOURCE} said $1 = ₦{rate:,.2f}, which can't be right. Dollar prices are unchanged.")
        return {**doc, "last_attempt_at": now}

    last = doc.get("live_rate")
    if last and _moved(rate, last) > SUSPICIOUS_JUMP:
        pending = doc.get("pending_rate")
        if not (pending and _moved(rate, pending) <= CONFIRM_WITHIN):
            await coll.update_one({"pair": PAIR}, {"$set": {"pending_rate": rate}})
            await _alert(db, f"{SOURCE} says $1 = ₦{rate:,.2f}, up from ₦{last:,.2f} at the last reading. Dollar "
                             f"prices are unchanged until the next reading confirms it.")
            return {**doc, "pending_rate": rate, "last_attempt_at": now}
        # Confirmed by a second reading: a real move, take it.

    update = {"live_rate": rate, "live_at": now, "source": SOURCE, "pending_rate": None}
    applied = doc.get("applied_rate")
    if not applied or _moved(rate, applied) >= REPRICE_THRESHOLD:
        update.update(applied_rate=rate, applied_at=now)
    await coll.update_one({"pair": PAIR}, {"$set": update}, upsert=True)
    return {**doc, **update, "last_attempt_at": now}


async def usd_rate(db, now: Optional[datetime] = None) -> float:
    """The naira-per-dollar rate dollar prices use (the feed's reading plus RATE_MARGIN), refreshed at
    most once a day. Never raises."""
    now = now or datetime.utcnow()
    try:
        doc = await db[COLLECTION].find_one({"pair": PAIR}) or {}
        live_at, tried_at = doc.get("live_at"), doc.get("last_attempt_at")
        stale = not live_at or now - live_at >= REFRESH_AFTER
        may_try = not tried_at or now - tried_at >= RETRY_AFTER
        if stale and may_try:
            async with _lock:
                fresh = await db[COLLECTION].find_one({"pair": PAIR}) or {}
                if fresh.get("last_attempt_at") == tried_at:  # nobody refreshed while we waited
                    doc = await refresh(db, now)
                else:
                    doc = fresh
        applied = doc.get("applied_rate")
        return round(float(applied) * (1 + RATE_MARGIN), 2) if applied else DEFAULT_NGN_PER_USD
    except Exception as e:  # noqa: BLE001 — a price page never fails over the rate
        print(f"[fx_rate] using the default rate: {e!r}", flush=True)
        return DEFAULT_NGN_PER_USD


def usd_price(ngn: float, ngn_per_usd: float) -> int:
    """A naira amount in whole US dollars (never below $1)."""
    return max(1, round(ngn / ngn_per_usd))
