"""Discount codes: the business makes them, the customer types one on the checkout page.

What a code takes off is worked out again every time the bag changes and once more when the order is placed,
and a code that has ended or run out by then is taken off before anyone agrees to a total."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, Optional

from pymongo.errors import DuplicateKeyError

from app.agents.catalog.models import iso, utcnow
from app.agents.orders.models import CANCELLED, DRAFT, EXPIRED, AWAITING_CUSTOMER, ORDERS, OrderError

CODES = "checkout_codes"
MOST_CODES = 100
MOST_TRIES = 25                 # wrong guesses on one order
_CODE = re.compile(r"^[A-Z0-9]{3,20}$")
LAGOS = timedelta(hours=1)


def tidy(code: Any) -> str:
    return re.sub(r"[\s-]+", "", str(code or "")).upper()[:40]


def _number(raw: Any, name: str, least: float, most: float) -> Optional[float]:
    if raw in (None, ""):
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not least <= raw <= most:
        raise OrderError(f"{name} must be between {least:,.0f} and {most:,.0f}.")
    return raw


def _clean(raw: dict) -> dict:
    kind = raw.get("kind")
    if kind not in ("percent", "amount"):
        raise OrderError("Choose a percentage or an amount.")
    value = _number(raw.get("value"), "The discount", 1, 100 if kind == "percent" else 100_000_000)
    if value is None:
        raise OrderError("Enter how much the code takes off.")
    least, uses = _number(raw.get("min_total"), "The smallest order", 0, 100_000_000), _number(raw.get("max_uses"), "The number of uses", 1, 1_000_000)
    ends = str(raw.get("ends_on") or "").strip()
    if ends:
        try:
            datetime.strptime(ends, "%Y-%m-%d")
        except ValueError:
            raise OrderError("Check the last day.")
    return {"kind": kind, "value": int(value) if kind == "percent" else round(value * 100), "min_total": round((least or 0) * 100),
            "max_uses": int(uses) if uses else None, "once": raw.get("once") is True, "ends_on": ends}


async def create(db, business_id: str, raw: dict, actor: str) -> dict:
    code = tidy(raw.get("code"))
    if not _CODE.match(code):
        raise OrderError("Use 3 to 20 letters and numbers for the code.")
    if await db[CODES].count_documents({"business_id": business_id}) >= MOST_CODES:
        raise OrderError("Delete a code you no longer use first.", 409)
    doc = {"_id": f"{business_id}:{code}", "business_id": business_id, "code": code, "currency": str(raw.get("currency") or "NGN").upper()[:3],
           **_clean(raw), "on": True, "created_by": actor, "created_at": utcnow()}
    try:
        await db[CODES].insert_one(doc)
    except DuplicateKeyError:
        raise OrderError(f"You already have a code called {code}.", 409, "duplicate")
    return doc


async def turn(db, business_id: str, code: str, on: bool) -> None:
    if not (await db[CODES].update_one({"_id": f"{business_id}:{tidy(code)}"}, {"$set": {"on": on}})).matched_count:
        raise OrderError("That code doesn't exist.", 404)


async def delete(db, business_id: str, code: str) -> None:
    await db[CODES].delete_one({"_id": f"{business_id}:{tidy(code)}"})


def _used(business_id: str, code: str) -> dict:
    return {"business_id": business_id, "code.code": code, "status": {"$nin": [DRAFT, AWAITING_CUSTOMER, "confirming", CANCELLED, EXPIRED]}}


async def listed(db, business_id: str) -> list[dict]:
    rows = await db[CODES].find({"business_id": business_id}).sort("created_at", -1).to_list(MOST_CODES)
    out = []
    for r in rows:
        used = await db[ORDERS].count_documents(_used(business_id, r["code"]))
        state = "off" if not r["on"] else "ended" if _ended(r, utcnow()) else "used_up" if r["max_uses"] and used >= r["max_uses"] else "on"
        out.append({k: r[k] for k in ("code", "kind", "value", "min_total", "max_uses", "once", "ends_on", "currency", "on")}
                   | {"used": used, "state": state, "created_at": iso(r["created_at"])})
    return out


def _ended(row: dict, now: datetime) -> bool:
    """The last day counts in full, on the shop's clock."""
    return bool(row["ends_on"]) and (now + LAGOS).strftime("%Y-%m-%d") > row["ends_on"]


async def usable(db, order: dict, code: str) -> dict:
    """The code, or an OrderError that says in plain words why it can't be used on this order."""
    row = await db[CODES].find_one({"_id": f"{order['business_id']}:{tidy(code)}"})
    if not row or not row["on"]:
        raise OrderError("That code isn't right. Check it and try again.", 422, "code")
    if _ended(row, utcnow()):
        raise OrderError("That code has ended.", 422, "code")
    if row["kind"] == "amount" and row["currency"] != order["currency"]:
        raise OrderError("That code can't be used on this order.", 422, "code")
    used = {**_used(order["business_id"], row["code"]), "_id": {"$ne": order["_id"]}}
    if row["max_uses"] and await db[ORDERS].count_documents(used) >= row["max_uses"]:
        raise OrderError("That code has been used up.", 422, "code")
    if row["once"]:
        phone = re.sub(r"\D", "", order["customer"].get("phone", ""))[-10:]
        same = [{"source_ref": order["source_ref"]}] if order.get("source_ref") else []
        if len(phone) == 10:
            same.append({"code.phone": phone})
        if same and await db[ORDERS].find_one({**used, "$or": same}):
            raise OrderError("You've already used that code.", 422, "code")
    return row


def held(row: dict) -> dict:
    """What the order keeps of the code."""
    return {k: row[k] for k in ("code", "kind", "value", "min_total")} | {"amount": 0}


def worth(code: Optional[dict], items: int) -> int:
    """What it takes off this many kobo of items. Delivery is never discounted."""
    if not code or items <= 0 or items < code["min_total"]:
        return 0
    return min(items, items * code["value"] // 100 if code["kind"] == "percent" else code["value"])
