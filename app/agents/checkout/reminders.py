"""One reminder about a bag left behind: three hours after the customer went quiet, never twice, and only while the
chat app still lets us write to them. A shop switches it on; it is off until then."""
from __future__ import annotations

from datetime import timedelta
from typing import Optional

from bson import ObjectId

from app.agents.catalog.models import utcnow
from app.agents.orders.models import EDITABLE, ORDERS

from . import switches
from .links import checkout_link

AFTER = timedelta(hours=3)          # quiet this long, in the chat and in the bag
TOO_OLD = timedelta(hours=24)       # a bag older than this isn't worth a nudge
BATCH = 200


def text_for(order: dict) -> str:
    """"Your Ginger Bone Straight is still in your bag, Ada. Want to finish your order?" """
    lines, first = order["lines"], (order["customer"].get("name") or "").split(" ")[0]
    what = lines[0]["snapshot"]["name"] + (f" and {len(lines) - 1} more" if len(lines) > 1 else "")
    return f"Your {what} is still in your bag{f', {first}' if first else ''}. Want to finish your order?"


async def _send(db, conv: dict, order: dict, transport=None) -> Optional[dict]:
    from app.agents.inbox import labels
    from app.agents.inbox.send import reply_window_open
    if not reply_window_open(conv) or labels.blocks(await labels.quiet(db, conv["workspace_id"], conv)):
        return None
    if await switches.stopped_for(db, order["business_id"], order["customer"].get("channel", "")):
        return None
    link = checkout_link(order)
    if not link:
        return None
    from .chat_buttons import _say
    return await _say(db, conv, f"{text_for(order)}\n{link}", f"bag:{order['_id']}", {"link_label": "Finish checking out"}, transport)


async def sweep(db, now=None, transport=None) -> int:
    """Run every few minutes. Each bag is claimed before its message goes, so two servers never both send."""
    from app.agents.inbox.entities import CONVERSATIONS
    now, sent = now or utcnow(), 0
    rows = await db[ORDERS].find({"source": "onebox", "status": {"$in": list(EDITABLE)}, "bag_reminded_at": None,
                                  "updated_at": {"$lte": now - AFTER, "$gte": now - TOO_OLD}, "lines.0": {"$exists": True}}
                                 ).to_list(BATCH)
    on: dict[str, bool] = {}
    for order in rows:
        biz = order["business_id"]
        if biz not in on:
            on[biz] = (await switches.read(db, biz))["bag_reminder"]
        ref = order.get("source_ref") or ""
        if not on[biz] or not ObjectId.is_valid(ref):
            continue
        conv = await db[CONVERSATIONS].find_one({"_id": ObjectId(ref), "workspace_id": biz})
        quiet_since = (conv or {}).get("last_activity_at")
        if not conv or (quiet_since and quiet_since.replace(tzinfo=None) > now - AFTER):
            continue                                            # they're still talking: no nudge mid-conversation
        won = await db[ORDERS].find_one_and_update({"_id": order["_id"], "bag_reminded_at": None, "updated_at": order["updated_at"]},
                                                   {"$set": {"bag_reminded_at": now}})
        if not won:
            continue
        try:
            if await _send(db, conv, order, transport):
                sent += 1
        except Exception as e:
            print(f"[Checkout] bag reminder for {order['order_number']} not sent: {type(e).__name__}: {e}", flush=True)
    return sent
