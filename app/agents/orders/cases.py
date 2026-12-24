"""Compliance: every cancel, return, refund, "not received" and failed delivery in one list, built from the
records that already exist. Nothing is stored here; each case points back at its order (and return or refund).

state: "needs_action" (the shop must decide), "in_progress" (decided, still moving), "closed"."""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Optional

from app.agents.catalog.models import utcnow

from . import progress, receipt
from .models import CANCELLED, DELIVERY_FAILED, ORDERS, REFUNDS
from .returns import RETURNS

NEEDS, MOVING, CLOSED = "needs_action", "in_progress", "closed"
STATES = (NEEDS, MOVING, CLOSED)
TYPES = ("cancel", "return", "refund", "not_received", "delivery_failed", "cancelled")
KEEP_CLOSED = timedelta(days=90)          # closed cases older than this drop off the list
ROWS = 500

WANTS = {"refund": "Wants their money back", "exchange": "Wants an exchange"}


def _who(order: dict) -> dict:
    c = order.get("customer") or {}
    return {"customer_name": c.get("name", ""), "customer_phone": c.get("phone", ""),
            "conversation_id": order.get("source_ref", "") if order.get("source") == "onebox" else ""}


def _case(order: dict, kind: str, key: str, state: str, title: str, opened, *, reason: str = "", note: str = "",
          photos: Optional[list] = None, amount: int = 0, ref: str = "", status: str = "", due=None, updated=None,
          actions: tuple = (), evidence: Optional[list] = None, shared: bool = False) -> dict:
    """`note`: the shop's answer (or what the customer said, for "not received"); `evidence`: the shop's photos."""
    return {"id": f"{kind}:{key}", "type": kind, "state": state, "title": title, "reason": reason, "note": note,
            "photos": photos or [], "evidence": evidence or [], "evidence_shared": shared, "amount": amount, "currency": order.get("currency", "NGN"), "ref": ref, "status": status,
            "order_id": order["_id"], "order_number": order.get("order_number", ""), "order_status": order.get("status", ""),
            "order_total": order.get("total", 0), "paid_amount": order.get("paid_amount", 0),
            "opened_at": opened, "updated_at": updated or opened, "due_at": due, "actions": list(actions), **_who(order)}


def _order_cases(order: dict, refunding: set[str]) -> list[dict]:
    out: list[dict] = []
    asked = order.get("cancel_request")
    if asked:
        st = asked.get("status")
        if order["status"] == CANCELLED:
            owed = order.get("refund_due") and order["_id"] not in refunding
            out.append(_case(order, "cancel", order["_id"], NEEDS if owed else CLOSED,
                             "Cancelled at the customer's request" + (", refund owed" if owed else ""), asked.get("at"),
                             reason=asked.get("reason", ""), updated=order.get("cancelled_at"), status="cancelled",
                             amount=order.get("paid_amount", 0) - order.get("refunded_amount", 0) if owed else 0,
                             actions=("refund",) if owed else ()))
        elif st == "asked":
            out.append(_case(order, "cancel", order["_id"], NEEDS, "Customer wants to cancel", asked.get("at"),
                             reason=asked.get("reason", ""), status="asked", actions=("cancel", "keep")))
        else:
            out.append(_case(order, "cancel", order["_id"], CLOSED, "You kept the order", asked.get("at"),
                             reason=asked.get("reason", ""), note=asked.get("note", ""), status="declined",
                             evidence=asked.get("evidence"), shared=asked.get("shared", False), updated=asked.get("decided_at")))
    elif order["status"] == CANCELLED and order.get("cancel_requested_by") != "system":
        owed = order.get("refund_due") and order["_id"] not in refunding
        by_customer = order.get("cancel_requested_by") == "customer"
        out.append(_case(order, "cancelled", order["_id"], NEEDS if owed else CLOSED,
                         ("Customer cancelled" if by_customer else "Shop cancelled") + (", refund owed" if owed else ""),
                         order.get("cancelled_at"), reason=order.get("cancel_reason", ""), status="cancelled",
                         amount=order.get("paid_amount", 0) - order.get("refunded_amount", 0) if owed else 0,
                         actions=("refund",) if owed else ()))
    r = order.get(receipt.FIELD) or {}
    if r.get("state") == receipt.DISPUTED:
        out.append(_case(order, "not_received", order["_id"], NEEDS, "Customer says it hasn't arrived", r.get("disputed_at"),
                         note=r.get("note", ""), status="disputed", actions=("ask_again", "refund")))
    elif r.get("state") == receipt.WAITING and r.get("asked_at"):
        again = r.get("asked_before") or {}
        out.append(_case(order, "not_received", order["_id"], MOVING,
                         "Asked the customer again" if again else "Waiting for the customer to confirm", r["asked_at"],
                         note=again.get("note", ""), status="waiting", due=r["asked_at"] + receipt.AUTO_AFTER,
                         actions=("ask_again",)))
    elif r.get("disputed_at") or r.get("asked_before"):
        out.append(_case(order, "not_received", order["_id"], CLOSED, "Arrived after all", r.get("disputed_at") or r.get("asked_at"),
                         note=r.get("note", ""), status=r.get("state", ""), updated=r.get("at")))
    if order["status"] != CANCELLED and progress.stage(order) == DELIVERY_FAILED:
        out.append(_case(order, "delivery_failed", order["_id"], NEEDS, "Delivery failed", order.get("updated_at"),
                         status="failed", actions=("open",)))
    return out


def _return_case(ret: dict, order: dict) -> dict:
    from .returns import item_name
    st = ret.get("status", "")
    state = {"requested": NEEDS, "approved": MOVING, "received": MOVING}.get(st, CLOSED)
    title = {"requested": "Return asked for", "approved": "Return approved, waiting for the item",
             "received": "Item back, decide what to do", "resolved": "Return finished", "rejected": "Return turned down"}.get(st, "Return")
    actions = {"requested": ("approve_return", "reject_return"), "approved": ("receive_return",),
               "received": ("resolve_return", "refund")}.get(st, ())
    name = item_name(order, ret)
    if st == "resolved" and ret.get("disposition"):
        title += {"restock": ", back on sale", "damaged": ", damaged", "write_off": ", written off"}.get(ret["disposition"], "")
    return _case(order, "return", ret["_id"], state, title, ret.get("created_at"),
                 reason=" · ".join(x for x in (f"{ret.get('quantity', 1)} × {name}" if name else "", ret.get("reason", ""),
                                               WANTS.get(ret.get("wants", ""), "")) if x),
                 note=ret.get("decision_note", ""), photos=ret.get("photos", []), ref=ret["_id"], status=st,
                 evidence=ret.get("decision_evidence"), shared=ret.get("decision_shared", False),
                 updated=ret.get("updated_at") or ret.get("created_at"),
                 actions=actions)


def _refund_case(ref: dict, order: dict) -> dict:
    st = ref.get("status", "")
    state = {"asking": NEEDS, "requested": MOVING}.get(st, CLOSED)
    title = {"asking": "Refund waiting for approval", "requested": "Refund approved, send the money",
             "completed": "Refund sent", "declined": "Refund declined"}.get(st, "Refund")
    actions = {"asking": ("approve_refund", "decline_refund"), "requested": ("refund_sent",)}.get(st, ())
    return _case(order, "refund", ref["_id"], state, title, ref.get("created_at"), reason=ref.get("reason", ""),
                 note=ref.get("decision_note", ""), amount=ref.get("amount", 0), ref=ref["_id"], status=st,
                 evidence=ref.get("decision_evidence"),
                 updated=ref.get("completed_at") or ref.get("decided_at") or ref.get("created_at"), actions=actions)


def _matches(case: dict, q: str) -> bool:
    q = q.strip().lower()
    return not q or any(q in str(case.get(k, "")).lower() for k in ("order_number", "customer_name", "customer_phone", "reason", "title"))


async def list_cases(db, business_id: str, state: str = "", kind: str = "", q: str = "") -> dict:
    since = utcnow() - KEEP_CLOSED
    rets = await db[RETURNS].find({"business_id": business_id}).sort("created_at", -1).to_list(ROWS)
    refs = await db[REFUNDS].find({"business_id": business_id}).sort("created_at", -1).to_list(ROWS)
    ids = {r["order_id"] for r in rets} | {r["order_id"] for r in refs}
    flt: dict[str, Any] = {"business_id": business_id, "$or": [
        {"cancel_request": {"$exists": True}}, {"status": CANCELLED, "cancelled_at": {"$gte": since}},
        {"refund_due": True}, {f"{receipt.FIELD}.state": {"$in": [receipt.WAITING, receipt.DISPUTED]}},
        {f"{receipt.FIELD}.disputed_at": {"$gte": since}},
        {f"{receipt.FIELD}.asked_before": {"$exists": True}, "updated_at": {"$gte": since}},
        {"lines.fulfilment_status": DELIVERY_FAILED},
        *([{"_id": {"$in": list(ids)}}] if ids else [])]}
    orders = {o["_id"]: o for o in await db[ORDERS].find(flt).sort("updated_at", -1).to_list(ROWS * 2)}
    refunding = {r["order_id"] for r in refs if r.get("status") in ("asking", "requested", "completed")}
    cases: list[dict] = []
    for o in orders.values():
        cases += _order_cases(o, refunding)
    cases += [_return_case(r, orders[r["order_id"]]) for r in rets if r["order_id"] in orders]
    cases += [_refund_case(r, orders[r["order_id"]]) for r in refs if r["order_id"] in orders]
    cases = [c for c in cases if c["state"] != CLOSED or (c["updated_at"] and c["updated_at"] >= since)]
    # Every number matches what a tap on it shows: tab counts follow the type and search, type counts follow the tab and search.
    found = [c for c in cases if _matches(c, q)]
    counts = {s: sum(1 for c in found if c["state"] == s and (not kind or c["type"] == kind)) for s in STATES}
    by_type = {t: sum(1 for c in found if c["type"] == t and (not state or c["state"] == state)) for t in TYPES}
    waiting = sum(1 for c in cases if c["state"] == NEEDS)
    rows = [c for c in found if (not state or c["state"] == state) and (not kind or c["type"] == kind)]
    rank = {NEEDS: 0, MOVING: 1, CLOSED: 2}
    rows.sort(key=lambda c: c["updated_at"] or c["opened_at"] or since, reverse=True)
    rows.sort(key=lambda c: rank[c["state"]])
    return {"cases": rows, "counts": counts, "by_type": by_type, "needs_action": waiting}
