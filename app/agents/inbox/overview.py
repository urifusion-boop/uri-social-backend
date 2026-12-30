"""The Messaging Overview: the whole conversation-to-sale operation in one read.

Everything here is counted from what is already stored — conversations, messages, orders,
the delivery balance and the setup checklist. Nothing is guessed, and money stays in kobo
(the frontend divides by 100), exactly like the sales insights. One call feeds the page so
it never fans out into a dozen requests.
"""
from __future__ import annotations

from datetime import timedelta

from app.agents.catalog.models import utcnow
from app.agents.inbox import business, labels, onebox, team_topics
from app.agents.inbox.entities import CONVERSATIONS, IDENTITIES, MESSAGES, Direction
from app.agents.orders.models import CANCELLED, COMPLETED, FULFILLED, ORDERS

try:  # these live beside the Onebox code; import defensively so the page degrades, never 500s
    from app.agents.orders import cases as _cases
except Exception:  # pragma: no cover
    _cases = None
try:
    from app.agents.delivery import balance as _dbalance
except Exception:  # pragma: no cover
    _dbalance = None

MOST = 5000                       # rows read for one period; plenty for an overview, bounded for safety
RECENT = 6                        # conversations / orders shown in the two lists
WALLET_LOW_KOBO = 10_000 * 100    # under ₦10,000 the delivery wallet is flagged low
DAYS = 30                         # the activity chart's longest range


def _closed(c: dict) -> bool:
    return (c.get("status") or "").lower() in ("closed", "done", "resolved", "archived")


def _paid(o: dict) -> int:
    """What the customer actually paid, net of refunds, in kobo."""
    return max(0, o.get("paid_amount", 0) - o.get("refunded_amount", 0))


def _order_tag(o: dict) -> str:
    if o.get("status") == CANCELLED:
        return "cancelled"
    if o.get("status") == COMPLETED or o.get("fulfilment_status") == FULFILLED:
        return "delivered"
    if o.get("paid_amount", 0) > 0:
        return "paid"
    return "open"


def _conv_tag(c: dict) -> str:
    if team_topics.shown(c):
        return "team"
    if c.get("needs_human"):
        return "waiting"
    if labels.pending_suggestion(c):
        return "suggestion"
    return "handled"


def _days_axis(now) -> list[str]:
    start = (now - timedelta(days=DAYS - 1)).date()
    return [(start + timedelta(days=i)).isoformat() for i in range(DAYS)]


async def overview(db, business_id: str) -> dict:
    now = utcnow()
    since30 = now - timedelta(days=DAYS)
    since7 = now - timedelta(days=7)
    today = now.date()
    axis = _days_axis(now)
    index = {d: i for i, d in enumerate(axis)}

    # ---- conversations active in the window (counts + the recent list) ----
    convs = await db[CONVERSATIONS].find(
        {"workspace_id": business_id, "last_activity_at": {"$gte": since30}}
    ).sort("last_activity_at", -1).to_list(MOST)
    open_convs = [c for c in convs if not _closed(c)]
    handed = [c for c in open_convs if team_topics.shown(c)]
    waiting = [c for c in open_convs if c.get("needs_human") and not team_topics.shown(c)]

    # names for the recent few, in one query
    recent_src = open_convs[:RECENT]
    id_set = {c["contact_identity_id"] for c in recent_src if c.get("contact_identity_id")}
    names: dict[str, str] = {}
    if id_set:
        from bson import ObjectId
        oids = [ObjectId(i) for i in id_set if ObjectId.is_valid(i)]
        async for ident in db[IDENTITIES].find({"_id": {"$in": oids}}):
            names[str(ident["_id"])] = ident.get("display_name") or ""
    recent_conversations = []
    for c in recent_src:
        last = await db[MESSAGES].find({"conversation_id": str(c["_id"])}).sort("received_at", -1).limit(1).to_list(1)
        recent_conversations.append({
            "id": str(c["_id"]),
            "name": names.get(c.get("contact_identity_id", ""), "") or "Customer",
            "platform": c.get("platform") or "",
            "excerpt": ((last[0].get("text") if last else "") or "")[:120],
            "at": c.get("last_activity_at"),
            "tag": _conv_tag(c),
        })

    # ---- Jane-handled share of replies (last 7 days) ----
    conv_ids = [str(c["_id"]) for c in convs]
    agent_out = total_out = 0
    if conv_ids:
        async for m in db[MESSAGES].find(
            {"conversation_id": {"$in": conv_ids}, "direction": Direction.OUTBOUND.value,
             "received_at": {"$gte": since7}}, {"actor_id": 1}).limit(MOST * 4):
            total_out += 1
            if m.get("actor_id") == labels.AGENT_ACTOR:
                agent_out += 1
    jane_handled_pct = round(agent_out / total_out * 100) if total_out else None

    # ---- orders: today's numbers, the recent list, and the 30-day series ----
    orders = await db[ORDERS].find(
        {"business_id": business_id, "source": "onebox", "test": {"$ne": True},
         "created_at": {"$gte": since30}}, {"lines.snapshot": 0}
    ).sort("created_at", -1).to_list(MOST)

    orders_today = money_in_today = 0
    conv_series = [0] * DAYS
    order_series = [0] * DAYS
    revenue_series = [0] * DAYS
    for o in orders:
        ca = o.get("created_at")
        if not ca:
            continue
        day = ca.date().isoformat()
        i = index.get(day)
        if i is not None:
            order_series[i] += 1
            revenue_series[i] += _paid(o)
        if ca.date() == today:
            orders_today += 1
            money_in_today += _paid(o)
    for c in convs:
        ca = c.get("created_at")
        if ca:
            i = index.get(ca.date().isoformat())
            if i is not None:
                conv_series[i] += 1

    # customer name lives on the order (order["customer"]["name"]); when the chat
    # never captured it, fall back to the linked conversation's contact identity —
    # the same place the inbox and recent-conversation names come from.
    recent_order_src = orders[:RECENT]
    conv_by_id = {str(c["_id"]): c for c in convs}
    missing_ids = set()
    for o in recent_order_src:
        if not (o.get("customer") or {}).get("name"):
            conv = conv_by_id.get(o.get("source_ref") or "")
            cid = conv.get("contact_identity_id") if conv else None
            if cid and cid not in names:
                missing_ids.add(cid)
    if missing_ids:
        from bson import ObjectId
        oids = [ObjectId(i) for i in missing_ids if ObjectId.is_valid(i)]
        async for ident in db[IDENTITIES].find({"_id": {"$in": oids}}):
            names[str(ident["_id"])] = ident.get("display_name") or ""

    def _order_customer(o: dict) -> str:
        nm = (o.get("customer") or {}).get("name") or ""
        if not nm:
            conv = conv_by_id.get(o.get("source_ref") or "")
            cid = conv.get("contact_identity_id") if conv else None
            if cid:
                nm = names.get(cid, "") or ""
        return nm

    recent_orders = [{
        "id": str(o["_id"]),
        "number": o.get("order_number") or "",
        "customer": _order_customer(o),
        "amount": o.get("paid_amount") or o.get("total_amount") or o.get("total") or 0,
        "currency": o.get("currency") or "NGN",
        "tag": _order_tag(o),
        "at": o.get("created_at"),
    } for o in recent_order_src]

    # ---- compliance cases that need the shop ----
    compliance = 0
    if _cases is not None:
        try:
            compliance = (await _cases.list_cases(db, business_id)).get("needs_action", 0)
        except Exception:  # pragma: no cover - a cases hiccup must not sink the page
            compliance = 0

    # ---- delivery wallet ----
    wallet_balance = 0
    if _dbalance is not None:
        try:
            wallet_balance = await _dbalance.get(db, business_id)
        except Exception:  # pragma: no cover
            wallet_balance = 0

    # ---- setup checklist (Jane readiness) ----
    try:
        setup = await business.checklist(db, business_id)
    except Exception:  # pragma: no cover
        setup = {"items": [], "done": 0, "total": 0, "asked": []}

    # ---- Onebox plan (so the overview can warn when AI replies aren't covered) ----
    try:
        subscription = await onebox.standing(db, business_id)
    except Exception:  # pragma: no cover
        subscription = {"status": "unknown", "active": True, "plan": "", "message": ""}

    return {
        "currency": "NGN",
        "counts": {
            "open": len(open_convs),
            "waiting": len(waiting),
            "team": len(handed),
            "compliance": compliance,
        },
        "today": {"orders": orders_today, "money_in": money_in_today},
        "jane_handled_pct": jane_handled_pct,
        "activity": {
            "days": axis,
            "conversations": conv_series,
            "orders": order_series,
            "revenue": revenue_series,
        },
        "recent_conversations": recent_conversations,
        "recent_orders": recent_orders,
        "setup": {
            "done": setup.get("done", 0),
            "total": setup.get("total", 0),
            "items": [{"key": i["key"], "title": i["title"], "done": i["done"],
                       "important": i.get("important", False)} for i in setup.get("items", [])],
            "asked": setup.get("asked", []),
        },
        "wallet": {
            "balance": wallet_balance,
            "currency": "NGN",
            "low": wallet_balance < WALLET_LOW_KOBO,
        },
        "subscription": subscription,
    }
