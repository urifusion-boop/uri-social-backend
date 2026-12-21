"""Customer messages about an order: one per event, logged with channel, recipient and result.

The message goes into the conversation the order came from. A customer with no chat on file is
logged as unreachable, never guessed at. Duplicates are dropped by the (order, kind, key) record."""
from __future__ import annotations

import uuid
from typing import Optional

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from app.agents.catalog.models import utcnow

from .models import ORDERS

NOTIFICATIONS = "order_notifications"


def _money(minor: int, currency: str) -> str:
    symbol = {"NGN": "₦", "USD": "$", "GBP": "£", "EUR": "€"}.get(currency, f"{currency} ")
    return f"{symbol}{minor / 100:,.0f}" if minor % 100 == 0 else f"{symbol}{minor / 100:,.2f}"


def message_for(kind: str, order: dict, payload: dict, actor: str, asked_to_pay: bool = True) -> tuple[str, str]:
    """(dedupe key, customer text); an empty text means nothing to send.

    asked_to_pay: whether anyone from the business asked the customer to pay. An order that ran out
    of time without that is the business's miss, not the customer's: they are not told it was cancelled."""
    n, cur = order["order_number"], order["currency"]
    if kind == "confirmed" and actor == "customer:checkout":
        from app.agents.checkout.links import checkout_link
        link = checkout_link(order)
        return "", (f"Thank you! Your order {n} is in. Total {_money(order['total'], cur)}."
                    + (f" You can see it any time here:\n{link}" if link else ""))
    if kind == "confirmed" and actor != "jane":
        return "", f"Your order {n} is confirmed. Total {_money(order['total'], cur)}. We'll send payment details shortly."
    if kind == "payment_status_changed":
        if order["payment_status"] == "paid":
            return f"paid", f"We've received your payment for order {n}. Thank you! We'll update you as it's prepared."
        if order["payment_status"] == "partially_paid":
            return f"part:{order['paid_amount']}", (f"We've received {_money(order['paid_amount'], cur)} for order {n}. "
                                                    f"The balance of {_money(order['due_amount'], cur)} is still due.")
    if kind == "payment_overpaid":
        return f"over:{payload.get('payment_id')}", (f"We received {_money(payload.get('extra', 0), cur)} more than you owed for order {n}. "
                                                     "We'll send the extra back to you.")
    if kind == "fulfilment_updated":
        status = payload.get("status")
        text = {"processing": f"Your order {n} is being prepared.", "fulfilled": f"Your order {n} is complete. Thank you!",
                "delivery_failed": f"There was a problem delivering order {n}. We'll be in touch to sort it out."}.get(status, "")
        return f"{payload.get('line_id')}:{status}", text
    if kind == "cancelled" and payload.get("requested_by") == "system" and not order["paid_amount"]:
        if not asked_to_pay:
            return "", ""
        return "", (f"Order {n} was cancelled because payment wasn't received in time, so nothing is held for you now. "
                    "If you'd still like it, just reply here.")
    if kind == "cancelled" and payload.get("requested_by") != "customer":
        due = f" Your refund of {_money(order['paid_amount'], cur)} will be handled by the team." if order["paid_amount"] else ""
        return "", f"Order {n} has been cancelled.{due}"
    if kind == "adjusted" and order["status"] in ("confirmed", "in_progress"):
        return f"rev:{payload.get('revision')}", (f"Order {n} was updated: the new total is {_money(order['total'], cur)}"
                                                   f" ({_money(order['due_amount'], cur)} still due).")
    if kind == "refund_status_changed" and payload.get("status") == "completed":
        return f"refund:{payload.get('refund_id')}", f"Your refund of {_money(payload.get('amount', 0), cur)} for order {n} has been sent."
    if kind == "return_status_changed" and payload.get("status") in ("approved", "rejected", "resolved"):
        return f"return:{payload.get('return_id')}:{payload.get('status')}", f"Update on your return for order {n}: {payload['status']}."
    return "", ""


async def _channel(db, order: dict) -> tuple[Optional[dict], Optional[dict]]:
    from app.agents.inbox.entities import CONVERSATIONS
    ref = order.get("source_ref") or ""
    if order.get("source") != "onebox" or not ObjectId.is_valid(ref):
        return None, None
    conv = await db[CONVERSATIONS].find_one({"_id": ObjectId(ref), "workspace_id": order["business_id"]})
    return conv, conv and {"platform": conv.get("platform"), "conversation_id": ref}


async def maybe(db, order_id: str, kind: str, actor: str, payload: dict, transport=None) -> Optional[dict]:
    order = await db[ORDERS].find_one({"_id": order_id})
    if not order:
        return None
    if payload.get("quiet"):
        return None
    asked = True
    if kind == "cancelled" and payload.get("requested_by") == "system" and not order["paid_amount"]:
        asked = await _asked_to_pay(db, order)
        if not asked:
            await _tell_team_it_lapsed(db, order)
    key, text = message_for(kind, order, payload, actor, asked)
    if not text:
        return None
    note = {"business_id": order["business_id"], "order_id": order_id, "kind": kind, "dedupe": f"{order_id}:{kind}:{key}",
            "text": text, "created_at": utcnow(), "recipient": order["customer"].get("name") or order["customer"].get("phone", ""),
            "result": "pending"}
    if await db[NOTIFICATIONS].find_one({"dedupe": note["dedupe"]}):
        return None
    conv, channel = await _channel(db, order)
    note["channel"] = (channel or {}).get("platform") or "none"
    try:
        await db[NOTIFICATIONS].insert_one({"_id": uuid.uuid4().hex, **note})
    except DuplicateKeyError:
        return None
    if not conv:
        return await _finish(db, note, "no_channel")
    try:
        from app.agents.inbox.accounts import account_for
        from app.agents.inbox.meta_transport import meta_transport
        from app.agents.inbox.agent import AGENT_ACTOR
        from app.agents.inbox.send import send_reply
        record = await send_reply(db, order["business_id"], channel["conversation_id"], text, idempotency_key=f"order:{note['dedupe']}"[:120],
                                  actor_id=AGENT_ACTOR, transport=transport or meta_transport, account=await account_for(db, conv) or {},
                                  order_update=True)
        return await _finish(db, note, "sent" if record.get("delivery") == "accepted" else f"not_sent:{record.get('failure_reason') or record.get('delivery')}")
    except Exception as e:                      # a message that can't go (closed window, bad token) never breaks the order
        return await _finish(db, note, f"not_sent:{str(e)[:120]}")


async def _asked_to_pay(db, order: dict) -> bool:
    """A payment request on the order, or a message from the team (in Uri or from their phone) after it
    was confirmed. Jane's own replies don't count: she never sends payment details."""
    from .models import PAYMENTS
    if await db[PAYMENTS].find_one({"order_id": order["_id"]}):
        return True
    conv, _ = await _channel(db, order)
    if not conv:
        return True                 # no chat to check: keep telling them, as before
    from app.agents.inbox.entities import MESSAGES
    from app.agents.inbox.labels import AGENT_ACTOR
    since = order.get("confirmed_at") or order.get("created_at")
    return bool(await db[MESSAGES].find_one({
        "workspace_id": order["business_id"], "conversation_id": str(conv["_id"]), "direction": "outbound",
        "actor_id": {"$nin": [AGENT_ACTOR, "", None]}, "automatic": {"$ne": True},   # not the phone app's auto-greeting
        **({"received_at": {"$gte": since}} if since else {})}))


async def _tell_team_it_lapsed(db, order: dict) -> None:
    """Put the chat back in front of the team: the customer said yes and nobody asked them to pay."""
    conv, _ = await _channel(db, order)
    if not conv:
        return
    from app.agents.inbox.entities import CONVERSATIONS
    await db[CONVERSATIONS].update_one({"_id": conv["_id"]}, {"$set": {
        "needs_human": True,
        "handoff_reason": f"Order {order['order_number']} lapsed: the customer confirmed it but was never sent payment details"}})


async def _finish(db, note: dict, result: str) -> dict:
    await db[NOTIFICATIONS].update_one({"dedupe": note["dedupe"]}, {"$set": {"result": result, "finished_at": utcnow()}})
    return {**note, "result": result}


async def history(db, business_id: str, order_id: str) -> list[dict]:
    return await db[NOTIFICATIONS].find({"business_id": business_id, "order_id": order_id}).sort("created_at", 1).to_list(100)
