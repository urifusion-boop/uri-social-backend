"""When customers can come for a pickup: the shop's days and hours, and the times offered at checkout.

Times are worked out in the shop's own clock (Lagos), every two hours from opening, never sooner than an hour from
now, for the coming week."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from app.agents.catalog.models import utcnow
from app.agents.orders.models import OrderError

HOURS = "checkout_pickup_hours"
ZONE = ZoneInfo("Africa/Lagos")
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
EVERY = timedelta(hours=2)
NOTICE = timedelta(hours=1)
AHEAD, MOST = 7, 9
_TIME = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


async def read(db, business_id: str) -> dict:
    row = await db[HOURS].find_one({"_id": business_id}) or {}
    return {"days": [d for d in row.get("days") or [] if d in range(7)], "from": row.get("from", "09:00"), "to": row.get("to", "18:00")}


async def save(db, business_id: str, body: Any, actor: str) -> dict:
    """{days: [0..6], from: "09:00", to: "18:00"}. No days: customers aren't asked for a time."""
    body = body if isinstance(body, dict) else {}
    days, start, end = body.get("days"), str(body.get("from") or ""), str(body.get("to") or "")
    if not isinstance(days, list) or not all(isinstance(d, int) and not isinstance(d, bool) and 0 <= d <= 6 for d in days):
        raise OrderError("Choose the days customers can come.", 422, "days")
    if not _TIME.match(start) or not _TIME.match(end) or start >= end:
        raise OrderError("Choose an opening time before the closing time.", 422, "hours")
    await db[HOURS].update_one({"_id": business_id}, {"$set": {"days": sorted(set(days)), "from": start, "to": end,
                                                               "changed_by": actor, "changed_at": utcnow()}}, upsert=True)
    return await read(db, business_id)


def _aware(at: Optional[datetime]) -> datetime:
    """Stored times are UTC without a zone; give them one before changing clocks."""
    at = at or utcnow()
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _at(day: datetime, hhmm: str) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return day.replace(hour=h, minute=m, second=0, microsecond=0)


def label(at: datetime, now: Optional[datetime] = None) -> str:
    """"Today 2pm", "Tomorrow 10am", "Tue 4:30pm", in the shop's clock."""
    local, today = _aware(at).astimezone(ZONE), _aware(now).astimezone(ZONE).date()
    hour = local.strftime("%I").lstrip("0") + (local.strftime(":%M") if local.minute else "") + local.strftime("%p").lower()
    gap = (local.date() - today).days
    return f"{'Today' if gap == 0 else 'Tomorrow' if gap == 1 else DAYS[local.weekday()]} {hour}"


def slots(hours: dict, now: Optional[datetime] = None, most: int = MOST) -> list[dict]:
    """[{at, label}] customers can choose, soonest first. Empty when the shop hasn't set its days."""
    now = _aware(now)
    if not hours["days"]:
        return []
    out, first = [], now.astimezone(ZONE)
    for n in range(AHEAD):
        day = first + timedelta(days=n)
        if day.weekday() not in hours["days"]:
            continue
        at, close = _at(day, hours["from"]), _at(day, hours["to"])
        while at < close and len(out) < most:
            if at >= now + NOTICE:
                out.append({"at": at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"), "label": label(at, now)})
            at += EVERY
    return out


def chosen(hours: dict, raw: Any, now: Optional[datetime] = None) -> Optional[datetime]:
    """The time the customer picked, if it's one still on offer (a little late is fine: the page was open a while)."""
    wanted = str(raw or "")
    late = _aware(now) - timedelta(minutes=30)
    hit = next((s for s in slots(hours, late, MOST * 3) if s["at"] == wanted), None)
    return datetime.fromisoformat(hit["at"].replace("Z", "+00:00")).replace(tzinfo=None) if hit else None
