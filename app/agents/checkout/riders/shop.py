"""Whether a shop offers riders, and where they collect from. Set once in the dashboard."""
from __future__ import annotations

import re
from typing import Any, Optional

from app.agents.catalog.models import utcnow
from app.agents.orders.models import OrderError

from . import practice
from .base import Courier, Place

SHOPS = "checkout_riders"


def ng_phone(raw: str) -> str:
    """The 11 digits a rider can call, or "" when it isn't a Nigerian mobile number."""
    d = re.sub(r"\D", "", raw or "")
    d = "0" + d[3:].lstrip("0") if d.startswith("234") else d
    return d if re.fullmatch(r"0[789]\d{9}", d) else ""


async def company() -> Optional[Courier]:
    return await practice.current()


async def _get(db, business_id: str) -> dict:
    return await db[SHOPS].find_one({"workspace_id": business_id}) or {}


async def ready(db, business_id: str) -> Optional[tuple[Courier, Place]]:
    """The company and where it collects from, when this shop offers riders."""
    s = await _get(db, business_id)
    c = await company() if s.get("on") else None
    return (c, Place(s["contact_name"], s["contact_phone"], s["address"])) if c else None


async def collects_from(db, business_id: str) -> Optional[tuple[Courier, Place]]:
    """The same, for an order already sold with a rider: turning riders off later doesn't strand it."""
    s = await _get(db, business_id)
    c = await company() if s.get("address") else None
    return (c, Place(s["contact_name"], s["contact_phone"], s["address"])) if c else None


async def view(db, business_id: str, can_edit: bool) -> dict:
    s, c = await _get(db, business_id), await company()
    return {"available": c is not None, "test": bool(c and c.test), "real_prices": bool(c and c.real_prices), "on": bool(s.get("on")),
            **{k: s.get(k, "") for k in ("address", "contact_name", "contact_phone")}, "can_edit": can_edit}


async def save(db, business_id: str, body: Any, actor: str) -> None:
    body = body if isinstance(body, dict) else {}
    if await company() is None:
        raise OrderError("Riders aren't available here yet.", 409)
    changes: dict[str, Any] = {"on": body.get("on") is True}
    if changes["on"]:
        get = lambda k, n: re.sub(r"\s+", " ", str(body.get(k) or "")).strip()[:n]
        changes.update(address=get("address", 300), contact_name=get("contact_name", 80), contact_phone=ng_phone(get("contact_phone", 30)))
        if len(changes["address"]) < 10:
            raise OrderError("Enter the full address the rider collects from, with the area and city.")
        if len(changes["contact_name"]) < 2:
            raise OrderError("Enter who the rider should ask for.")
        if not changes["contact_phone"]:
            raise OrderError("Enter a Nigerian mobile number for the rider to call, such as 0803 555 0142.")
    await db[SHOPS].update_one({"workspace_id": business_id}, {"$set": {**changes, "updated_at": utcnow(), "updated_by": actor}}, upsert=True)
