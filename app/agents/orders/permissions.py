"""Who can do what on orders: how much each role may refund without asking, and who may change where money goes.

The owner can do everything and is the only one who changes these rules. Anyone in the team can pack and send.
Above their limit, a manager or a support person can still ask for a refund: it waits for someone allowed to approve
it. Jane never refunds and never changes payment settings; none of her tools can."""
from __future__ import annotations

from typing import Any

from app.agents.catalog.models import utcnow

from .models import REFUNDS, OrderError

RULES = "order_permissions"
OWNER, MANAGER, STAFF = "owner", "manager", "staff"
ANY, UP_TO, ASK = "any", "upto", "ask"
DEFAULT = {"manager_refund": {"mode": UP_TO, "limit": 5_000_000}, "staff_refund": {"mode": ASK, "limit": 0}, "manager_payments": False}
MOST = 1_000_000_000                        # kobo; ₦10m, a ceiling on any limit typed in
COUNTED = ("asking", "requested", "completed")


async def role_of(db, brand_ctx: dict) -> str:
    """The same answer the orders and catalog routes use: the brand's own user is the owner."""
    if not brand_ctx.get("agency_id"):
        return OWNER
    from app.services.AgencyService import AgencyService
    return MANAGER if await AgencyService.is_agency_admin(brand_ctx["user_id"], brand_ctx["agency_id"], db) else STAFF


def _rule(raw: Any, default: dict, modes: tuple) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    mode = raw.get("mode") if raw.get("mode") in modes else default["mode"]
    limit = raw.get("limit")
    limit = limit if isinstance(limit, int) and not isinstance(limit, bool) and 0 < limit <= MOST else default["limit"]
    return {"mode": mode, "limit": limit if mode == UP_TO else 0}


async def read(db, business_id: str) -> dict:
    doc = await db[RULES].find_one({"_id": business_id}) or {}
    return {"manager_refund": _rule(doc.get("manager_refund"), DEFAULT["manager_refund"], (ANY, UP_TO, ASK)),
            "staff_refund": _rule(doc.get("staff_refund"), DEFAULT["staff_refund"], (UP_TO, ASK)),
            "manager_payments": bool(doc.get("manager_payments", DEFAULT["manager_payments"]))}


async def save(db, business_id: str, body: Any, actor: str) -> dict:
    body = body if isinstance(body, dict) else {}
    for key, modes in (("manager_refund", (ANY, UP_TO, ASK)), ("staff_refund", (UP_TO, ASK))):
        r = body.get(key)
        if r is None:
            continue
        if not isinstance(r, dict) or r.get("mode") not in modes:
            raise OrderError("Choose who can refund.", 422, "bad_rule")
        if r["mode"] == UP_TO and not (isinstance(r.get("limit"), int) and not isinstance(r.get("limit"), bool) and 0 < r["limit"] <= MOST):
            raise OrderError("Enter an amount up to ₦10,000,000.", 422, "bad_limit")
    if "manager_payments" in body and not isinstance(body["manager_payments"], bool):
        raise OrderError("Choose yes or no.", 422, "bad_rule")
    now = {**await read(db, business_id), **{k: body[k] for k in ("manager_refund", "staff_refund", "manager_payments") if k in body}}
    clean = {"manager_refund": _rule(now["manager_refund"], DEFAULT["manager_refund"], (ANY, UP_TO, ASK)),
             "staff_refund": _rule(now["staff_refund"], DEFAULT["staff_refund"], (UP_TO, ASK)),
             "manager_payments": now["manager_payments"]}
    await db[RULES].update_one({"_id": business_id}, {"$set": {**clean, "updated_at": utcnow(), "updated_by": actor}}, upsert=True)
    return clean


def refund_ok(rules: dict, role: str, total: int) -> bool:
    """May this role send a refund that brings the order's refunds to `total`, without asking anyone?"""
    if role == OWNER:
        return True
    rule = rules["manager_refund"] if role == MANAGER else rules["staff_refund"]
    return rule["mode"] == ANY or (rule["mode"] == UP_TO and total <= rule["limit"])


def payments_ok(rules: dict, role: str) -> bool:
    return role == OWNER or (role == MANAGER and rules["manager_payments"])


async def refunded_so_far(db, order_id: str, leave_out: str = "") -> int:
    rows = await db[REFUNDS].find({"order_id": order_id, "status": {"$in": list(COUNTED)}}).to_list(200)
    return sum(r["amount"] for r in rows if r["_id"] != leave_out)


async def can_refund(db, business_id: str, role: str, order_id: str, amount: int, leave_out: str = "") -> bool:
    return refund_ok(await read(db, business_id), role, await refunded_so_far(db, order_id, leave_out) + amount)


async def can_change_payments(db, business_id: str, role: str) -> bool:
    return payments_ok(await read(db, business_id), role)


async def view(db, business_id: str, role: str, user_id: str = "") -> dict:
    return {**await read(db, business_id), "role": role, "user_id": user_id, "can_edit": role == OWNER}


async def tell_owner(db, business_id: str, title: str, text: str) -> None:
    """In the owner's notifications. Never stops the request it is about."""
    try:
        from app.agents.inbox.agent import _owner_of
        from app.services.brand_notifier import notify_in_app
        if user_id := await _owner_of(db, business_id):
            await notify_in_app(db, user_id, business_id, "refund_asked", title, text, "/workspace")
    except Exception as e:
        print(f"[Orders] owner not told about a refund: {type(e).__name__}: {e}", flush=True)
