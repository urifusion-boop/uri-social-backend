"""Sales from chats: how far people got, from asking about an item to having it delivered, over the last days.

Every step after the first follows the same bags: the ones started in chats during the period. The first step counts
chats where someone showed interest in an item: Jane sent its photo (`item_shown_at`), the chat was marked as wanting to buy, or a bag
was started. Test orders are left out. Only what is already stored is used, nothing is guessed."""
from __future__ import annotations

from datetime import timedelta
from app.agents.catalog.models import utcnow
from app.agents.inbox.entities import CONVERSATIONS
from app.agents.orders.models import CANCELLED, COMPLETED, EDITABLE, EXPIRED, FULFILLED, ORDERS, PAID, PAYMENTS, OrderError

from . import fees

RANGES = (7, 30, 90)
MOST = 5000                                 # bags read for one period; the answer says when there were more
LEFT_AFTER = timedelta(hours=24)            # a bag untouched this long counts as left
CHANNELS = ("whatsapp", "instagram", "facebook", "tiktok")         # facebook is Messenger


def _paid(o: dict) -> bool:
    return o.get("paid_amount", 0) > 0


def _delivered(o: dict) -> bool:
    return o["status"] == COMPLETED or o.get("fulfilment_status") == FULFILLED


async def sales(db, business_id: str, days: int) -> dict:
    if days not in RANGES:
        raise OrderError("Choose 7, 30 or 90 days.", 422, "bad_range")
    now = utcnow()
    since = now - timedelta(days=days)
    bags = await db[ORDERS].find(
        {"business_id": business_id, "source": "onebox", "created_at": {"$gte": since}, "test": {"$ne": True}},
        {"lines.snapshot": 0}).to_list(MOST + 1)
    more, bags = len(bags) > MOST, bags[:MOST]

    # People who showed interest in an item
    chats = {o["source_ref"] for o in bags if o.get("source_ref")}
    async for c in db[CONVERSATIONS].find({"workspace_id": business_id, "last_activity_at": {"$gte": since}, "$or": [
            {"item_shown_at": {"$gte": since}}, {"lead_stage": {"$nin": ["", None]}}]}, {"_id": 1}).limit(MOST * 4):
        chats.add(str(c["_id"]))

    opened = [o for o in bags if o.get("opened_at") or o.get("details_at")]
    paid = [o for o in bags if _paid(o)]
    delivered = [o for o in paid if _delivered(o)]

    # What came off the paid ones, in the currency most of them were paid in
    currency = max({o["currency"] for o in paid} or {"NGN"}, key=lambda c: sum(1 for o in paid if o["currency"] == c))
    mine = [o for o in paid if o["currency"] == currency]
    ids = [o["_id"] for o in mine]
    provider = 0
    async for p in db[PAYMENTS].find({"order_id": {"$in": ids}, "status": PAID, "provider_fee": {"$gt": 0}}, {"provider_fee": 1}):
        provider += p["provider_fee"]
    uri = sum(line.get("fee", 0) for line in await db[fees.LEDGER].find(
        {"business_id": business_id, "kind": "sale", "order_id": {"$in": ids}}, {"fee": 1}).to_list(len(ids) + 1))
    sold = sum(o["paid_amount"] - o.get("refunded_amount", 0) for o in mine)

    by: dict[str, int] = {}
    for o in paid:
        ch = ((o.get("customer") or {}).get("channel") or "").lower()
        ch = "facebook" if ch == "messenger" else ch
        by[ch if ch in CHANNELS else "other"] = by.get(ch if ch in CHANNELS else "other", 0) + 1

    # Why the rest didn't pay
    failed_ids = set()
    unpaid = [o for o in bags if not _paid(o)]
    async for p in db[PAYMENTS].find({"order_id": {"$in": [o["_id"] for o in unpaid]}, "status": "failed"}, {"order_id": 1}):
        failed_ids.add(p["order_id"])
    why: dict[str, int] = {"left": 0, "failed": 0, "cancelled": 0, "paused": 0, "waiting": 0}
    for o in unpaid:
        stale = (now - o["updated_at"].replace(tzinfo=None)) > LEFT_AFTER if o.get("updated_at") else True
        if o["_id"] in failed_ids:
            why["failed"] += 1
        elif o.get("stopped_told_at"):
            why["paused"] += 1
        elif o["status"] == CANCELLED:
            why["cancelled"] += 1
        elif o["status"] == EXPIRED or (o["status"] in EDITABLE and stale):
            why["left"] += 1
        else:
            why["waiting"] += 1

    return {
        "days": days, "currency": currency, "more": more,
        "total": {"paid_orders": len(paid), "sales": sold, "payment_fees": provider, "uri_fees": uri,
                  "you_got": sold - provider - uri, "refunded_orders": sum(1 for o in paid if o.get("refunded_amount", 0) > 0)},
        "steps": [{"key": "asked", "count": max(len(chats), len(bags))}, {"key": "bag", "count": len(bags)},
                  {"key": "opened", "count": len(opened)}, {"key": "paid", "count": len(paid)},
                  {"key": "delivered", "count": len(delivered)}],
        "channels": sorted(({"channel": k, "orders": v} for k, v in by.items()), key=lambda r: (-r["orders"], r["channel"])),
        "why": why,
    }

