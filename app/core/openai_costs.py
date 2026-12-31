"""Pull billed OpenAI spend across *every* project from OpenAI's own Costs API,
so the admin AI Usage page can show the authoritative cross-project money view —
uri-social's feature projects, Shiplog, and anything else on the org — next to
our own per-call audit log.

Needs an **org admin key** (sk-admin-...) in settings.OPENAI_ADMIN_KEY; the
per-project API keys cannot read org costs. When no admin key is set, callers
get {"available": False, ...} and the page shows a short "add an admin key"
state — nothing breaks.

Docs: https://developers.openai.com/api/reference/resources/admin/subresources/organization/subresources/usage/methods/costs/
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Optional

import httpx

from app.core.config import settings

_COSTS_URL = "https://api.openai.com/v1/organization/costs"
_PROJECTS_URL = "https://api.openai.com/v1/organization/projects"

# Small in-process cache: the Costs API is slow and rate-limited. Kept short so the billed figures
# stay close to OpenAI's own dashboard (they can still lag a little — OpenAI finalises each day's
# cost over time). The response carries `as_of` so the page can show how fresh the number is.
_CACHE: dict = {}
_TTL = 300  # 5 minutes
_PROJECTS_CACHE: dict = {"at": 0.0, "names": {}}


def is_available() -> bool:
    return bool((settings.OPENAI_ADMIN_KEY or "").strip())


async def _get_project_names(client: httpx.AsyncClient, headers: dict) -> dict:
    """proj_... -> human name, best-effort and cached; raw id on any failure."""
    now = time.time()
    if _PROJECTS_CACHE["names"] and now - _PROJECTS_CACHE["at"] < 3600:
        return _PROJECTS_CACHE["names"]
    names: dict = {}
    try:
        after = None
        for _ in range(20):  # page guard
            params = {"limit": 100, "include_archived": "true"}
            if after:
                params["after"] = after
            r = await client.get(_PROJECTS_URL, headers=headers, params=params, timeout=30)
            if r.status_code != 200:
                break
            body = r.json()
            for p in body.get("data", []):
                if p.get("id"):
                    names[p["id"]] = p.get("name") or p["id"]
            if not body.get("has_more"):
                break
            after = body.get("last_id")
        _PROJECTS_CACHE.update(at=now, names=names)
    except Exception:
        pass
    return names


async def fetch_costs(days: int = 30) -> dict:
    """Billed OpenAI cost over the last `days`, grouped by project and by day.

    Returns {available, currency, total, by_project:[{project_id,name,cost}],
    by_day:[{day,cost}], days, cached, error?}. Never raises.
    """
    days = max(1, min(int(days or 30), 180))
    if not is_available():
        return {"available": False, "reason": "no_admin_key", "days": days,
                "total": 0.0, "by_project": [], "by_day": []}

    key = f"costs:{days}"
    hit = _CACHE.get(key)
    if hit and time.time() - hit["at"] < _TTL:
        return {**hit["data"], "cached": True,
                "as_of": datetime.fromtimestamp(hit["at"], tz=timezone.utc).isoformat()}

    headers = {"Authorization": f"Bearer {settings.OPENAI_ADMIN_KEY.strip()}"}
    # start_time is inclusive Unix seconds; day-aligned to UTC midnight.
    start_dt = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start_time = int(start_dt.timestamp()) - (days - 1) * 86400

    by_project: dict = {}
    by_day: dict = {}
    currency = "usd"
    try:
        async with httpx.AsyncClient() as client:
            page: Optional[str] = None
            for _ in range(200):  # hard page guard
                params = {
                    "start_time": start_time,
                    "bucket_width": "1d",
                    "group_by": "project_id",
                    "limit": 180,
                }
                if page:
                    params["page"] = page
                r = await client.get(_COSTS_URL, headers=headers, params=params, timeout=45)
                if r.status_code != 200:
                    return {"available": True, "error": f"openai {r.status_code}: {r.text[:200]}",
                            "days": days, "total": 0.0, "by_project": [], "by_day": []}
                body = r.json()
                for bucket in body.get("data", []):
                    bstart = bucket.get("start_time")
                    day = datetime.fromtimestamp(bstart, tz=timezone.utc).strftime("%Y-%m-%d") if bstart else "?"
                    for row in bucket.get("results", []):
                        amt = (row.get("amount") or {})
                        val = float(amt.get("value") or 0.0)
                        currency = amt.get("currency") or currency
                        pid = row.get("project_id") or "unattributed"
                        by_project[pid] = by_project.get(pid, 0.0) + val
                        by_day[day] = by_day.get(day, 0.0) + val
                if not body.get("has_more"):
                    break
                page = body.get("next_page")
                if not page:
                    break

            names = await _get_project_names(client, headers)
    except Exception as e:  # network/parse — degrade, don't crash the page
        return {"available": True, "error": str(e)[:200], "days": days,
                "total": 0.0, "by_project": [], "by_day": []}

    projects = sorted(
        ({"project_id": pid, "name": names.get(pid, pid), "cost": round(v, 4)}
         for pid, v in by_project.items()),
        key=lambda x: x["cost"], reverse=True,
    )
    days_list = [{"day": d, "cost": round(by_day[d], 4)} for d in sorted(by_day)]
    now = time.time()
    data = {
        "available": True,
        "currency": currency,
        "total": round(sum(by_project.values()), 4),
        "by_project": projects,
        "by_day": days_list,
        "days": days,
        "cached": False,
        "as_of": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
    }
    _CACHE[key] = {"at": now, "data": data}
    return data
