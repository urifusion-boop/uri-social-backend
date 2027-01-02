"""Customer messages about an order: one per event, logged with channel, recipient and result.

The message goes into the conversation the order came from. A customer with no chat on file is
logged as unreachable, never guessed at. Duplicates are dropped by the (order, kind, key) record."""
from __future__ import annotations

import uuid
from typing import Optional

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from app.agents.catalog.models import utcnow

from . import update_route, updates
from .models import ORDERS
from .progress import stage, way

NOTIFICATIONS = "order_notifications"


def _money(minor: int, currency: str) -> str:
    symbol = {"NGN": "₦", "USD": "$", "GBP": "£", "EUR": "€"}.get(currency, f"{currency} ")
    return f"{symbol}{minor / 100:,.0f}" if minor % 100 == 0 else f"{symbol}{minor / 100:,.2f}"


def _items_summary(order: dict) -> str:
    """Each line of the order, so a customer coming back to the chat sees exactly what they ordered, not just a
    total: "• 2× Dev Cap (khaki) — ₦12,000"."""
    cur = order["currency"]
    rows = []
    for line in order.get("lines", []):
        snap = line.get("snapshot") or {}
        name = snap.get("name") or "Item"
        if snap.get("variant"):
            name += f" ({snap['variant']})"
        rows.append(f"• {line['quantity']}× {name} — {_money(line.get('line_total') or 0, cur)}")
    return "\n".join(rows)


def _see_you(order: dict) -> str:
    at = (order.get("delivery") or {}).get("pickup_at")
    if not at:
        return ""
    from app.agents.checkout.pickup import label
    day, hour = label(at).split(" ", 1)
    return f" See you {day.lower() if day in ('Today', 'Tomorrow') else 'on ' + day} at {hour}."


def message_for(kind: str, order: dict, payload: dict, actor: str, asked_to_pay: bool = True) -> tuple[str, str]:
    """(dedupe key, customer text); an empty text means nothing to send.

    asked_to_pay: whether anyone from the business asked the customer to pay. An order that ran out
    of time without that is the business's miss, not the customer's: they are not told it was cancelled."""
    n, cur = order["order_number"], order["currency"]
    if kind == "confirmed" and actor == "customer:checkout":
        from app.agents.checkout.links import checkout_link
        link = checkout_link(order)
        items = _items_summary(order)
        return "", (f"Thank you! Your order {n} is in 🎉\n{items}\nTotal {_money(order['total'], cur)}."
                    + (f"\nYou can see it any time here:\n{link}" if link else ""))
    if kind == "confirmed" and actor != "jane":
        return "", f"Your order {n} is confirmed. Total {_money(order['total'], cur)}. We'll send payment details shortly."
    if kind == "shop_approved":
        from app.agents.checkout.links import checkout_link
        link = checkout_link(order)
        return "ok", (f"Good news! Your order {n} is confirmed. Total {_money(order['due_amount'], cur)}."
                      + (f" You can pay here:\n{link}" if link else " We'll send payment details shortly."))
    if kind == "payment_status_changed":
        if order["payment_status"] == "paid":
            return f"paid", f"We've received your payment for order {n}. Thank you! We'll update you as it's prepared."
        if order["payment_status"] == "partially_paid":
            return f"part:{order['paid_amount']}", (f"We've received {_money(order['paid_amount'], cur)} for order {n}. "
                                                    f"The balance of {_money(order['due_amount'], cur)} is still due.")
    if kind == "pay_on_delivery":
        when = "pick it up" if way(order) == "pickup" else "it arrives"
        return "cod", f"Got it. You'll pay {_money(order['due_amount'], cur)} for order {n} when {when}. We'll let you know as it moves."
    if kind == "paid_late":
        got, item = _money(payload.get("amount", 0), cur), payload.get("item") or "something in it"
        text = {"reopened": f"We've received your payment for order {n}. It came in after the time to pay had run out, "
                            "but everything was still available, so your order is going ahead. Thank you!",
                "sold_out": f"Your payment of {got} for order {n} came in after the time to pay had run out, and {item} has sold out since. "
                            "We'll send your money back. If you'd like something similar instead, just reply here.",
                "closed": f"We received {got} for order {n}, but this order had already closed. We'll send your money back.",
                }.get(payload.get("outcome"), "")
        return f"late:{payload.get('outcome')}:{order['paid_amount']}", text
    if kind == "payment_overpaid":
        return f"over:{payload.get('payment_id')}", (f"We received {_money(payload.get('extra', 0), cur)} more than you owed for order {n}. "
                                                     "We'll send the extra back to you.")
    if kind == "delivery_booked":
        pin = f" Give the rider this code when it arrives: {payload['pin']}." if payload.get("pin") else ""
        return f"booked:{payload.get('job_id')}", (f"A rider has been booked for your order {n}. "
                                                    f"Track it here: {payload.get('tracking_url')}.{pin}")
    if kind == "delivery_rider":
        phone = f" ({payload['phone']})" if payload.get("phone") else ""
        ride = " ".join(x for x in (payload.get("vehicle"), payload.get("plate")) if x)
        on = f" on a {ride}" if ride else ""
        track = f" Track it here: {payload['tracking_url']}" if payload.get("tracking_url") else ""
        who = (f"{payload['name']}{phone} is your rider for order {n}{on}." if payload.get("name")
               else f"A rider{phone} has been assigned to order {n}{on}.")
        return f"rider:{payload.get('job_id')}:{payload.get('phone') or payload.get('name')}", (
            f"{who} They're on the way to pick it up.{track}")
    if kind == "delivery_status":
        status, job = payload.get("status"), payload.get("job_id")
        text = {"cancelled": f"The delivery for order {n} was cancelled. We'll be in touch about a new time."}.get(status, "")
        return f"{job}:{status}", text
    if kind in ("receipt_asked", "receipt_reminder"):
        from .receipt import WAITING
        r = order.get("receipt") or {}
        if r.get("state") != WAITING:
            return "", ""
        got = "collected" if way(order) == "pickup" else "delivered"
        if kind == "receipt_asked":
            return f"ask:{r['asked_at'].isoformat()}", (f"Your order {n} has been marked {got}. Did you get it? Please let us know, "
                                                         "it only takes a tap.")
        return f"remind:{r['asked_at'].isoformat()}", (f"Did you get your order {n}? Please let us know, it only takes a tap. If we "
                                                        "don't hear from you in 2 days, we'll take it that it arrived safely.")
    if kind == "receipt_confirmed" and payload.get("by") == "customer":         # in the chat, Jane thanks them herself
        return "thanks", f"Thank you for confirming you got order {n}! If anything isn't right, just tell us here."
    if kind == "receipt_disputed" and actor != "jane":                         # in the chat, Jane answers herself
        return f"{(order.get('receipt') or {}).get('disputed_at')}", (
            f"Sorry about that. We've told the shop that order {n} hasn't reached you, and they'll sort it out with you here.")
    if kind == "fulfilment_updated":
        # Said once for the whole order, when all of it has got that far. A new try after a failed delivery is news again.
        status, pickup = payload.get("status"), way(order) == "pickup"
        if status != stage(order):
            return "", ""
        if status == "fulfilled" and (order.get("receipt") or {}).get("state") == "waiting":
            return "", ""                       # the "did you get it?" message says it
        had = sum(x["fulfilment_status"] in ("fulfilled", "returned") for x in order["lines"]) if status != "fulfilled" else 0
        your = f"The rest of your order {n}" if had else f"Your order {n}"
        rider = f"\n{order['delivery_note']}" if order.get("delivery_note") else ""
        if status == "on_the_way":
            pin = (order.get("delivery") or {}).get("pin")
            rider += f"\nGive the rider this code when it arrives: {pin}." if pin else ""
        text = {"processing": f"{your} is being prepared.",
                "packed": f"{your} is ready. You can come and pick it up.{_see_you(order)}" if pickup else f"{your} is packed and will be on its way soon.",
                "on_the_way": f"{your} is on its way! Please keep your phone close so the rider can reach you.{rider}",
                "fulfilled": f"Your order {n} is complete. Thank you! If anything isn't right, just tell us here.",
                "delivery_failed": f"There was a problem delivering order {n}. We'll be in touch to sort it out."}.get(status, "")
        return f"{status}:{order.get('delivery_tries', 0)}:{had}", text
    if kind == "cancelled" and payload.get("requested_by") == "system" and not order["paid_amount"]:
        if not asked_to_pay:
            return "", ""
        return "", (f"Order {n} was cancelled because payment wasn't received in time, so nothing is held for you now. "
                    "If you'd still like it, just reply here.")
    if kind == "cancelled" and payload.get("requested_by") == "customer":
        # The customer cancelled it themselves, from the order page. Tell them it's done, in the chat, so they have
        # a clear trail — and offer to start again. The "See all items" button is added below in maybe().
        due = f" Your refund of {_money(order['paid_amount'], cur)} will be handled by the team." if order["paid_amount"] else ""
        return "", f"Your order {n} has been cancelled.{due} Would you like to start a new order? Tap See all items below."
    if kind == "cancelled" and payload.get("requested_by") != "customer":
        due = f" Your refund of {_money(order['paid_amount'], cur)} will be handled by the team." if order["paid_amount"] else ""
        return "", f"Order {n} has been cancelled.{due}"
    if kind == "cancel_declined":
        return f"{(order.get('cancel_request') or {}).get('at')}", (
            f"We couldn't cancel order {n}, so it's still going ahead." + (f"\n{payload['note']}" if payload.get("note") else " Reply here if you want to talk about it."))
    if kind == "adjusted" and order["status"] in ("confirmed", "in_progress"):
        return f"rev:{payload.get('revision')}", (f"Order {n} was updated: the new total is {_money(order['total'], cur)}"
                                                   f" ({_money(order['due_amount'], cur)} still due).")
    if kind == "refund_status_changed" and payload.get("status") == "completed":
        return f"refund:{payload.get('refund_id')}", f"Your refund of {_money(payload.get('amount', 0), cur)} for order {n} has been sent."
    if kind == "return_status_changed":
        what, note = payload.get("item") or "your item", f"\n{payload['note']}" if payload.get("note") else ""
        text = {"approved": f"Your return for order {n} is approved ({what}).{note or ' Reply here and we will arrange it with you.'}",
                "rejected": f"We couldn't accept the return for order {n} ({what}).{note or ' Reply here if you want to talk about it.'}",
                "received": f"We've received your return for order {n} ({what}). We'll check it and message you.",
                "resolved": f"Your return for order {n} is complete ({what}). If a refund is due, we'll message you when it's sent.",
                }.get(payload.get("status"), "")
        return f"return:{payload.get('return_id')}:{payload.get('status')}", text
    return "", ""


async def _channel(db, order: dict) -> tuple[Optional[dict], Optional[dict]]:
    from app.agents.inbox.entities import CONVERSATIONS
    ref = order.get("source_ref") or ""
    if order.get("source") != "onebox" or not ObjectId.is_valid(ref):
        return None, None
    conv = await db[CONVERSATIONS].find_one({"_id": ObjectId(ref), "workspace_id": order["business_id"]})
    return conv, conv and {"platform": conv.get("platform"), "conversation_id": ref}


def shared_photos(payload: dict) -> list[dict]:
    """The shop's evidence, when it chose to send it with its answer."""
    if not payload.get("share"):
        return []
    return [{"item_id": "", "name": "Photo", "url": u, "caption": ""} for u in payload.get("evidence") or [] if isinstance(u, str)][:6]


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
        return await _finish(db, note, "sent:email" if await _emailed(db, order, text) else "no_channel")
    try:
        from app.agents.inbox.send import reply_window_open
        if conv.get("kind") != "comment" and not reply_window_open(conv):
            return await _finish(db, note, await _late(db, order, conv, kind, payload, text, note["dedupe"]))
        from app.agents.inbox.accounts import account_for
        from app.agents.inbox.meta_transport import meta_transport
        from app.agents.inbox.agent import AGENT_ACTOR
        from app.agents.inbox.send import send_reply
        extras = {}
        if kind in ("receipt_asked", "receipt_reminder"):
            from .receipt import replies
            extras = {"replies": replies(order)}
        if kind == "cancelled" and payload.get("requested_by") == "customer":
            from app.agents.checkout.shop import link_for
            url = await link_for(db, conv)
            if url:                                    # a tappable "See all items" so they can start a new order at once
                text, extras = f"{text}\n{url}", {"link_label": "See all items"}
        record = await send_reply(db, order["business_id"], channel["conversation_id"], text, idempotency_key=f"order:{note['dedupe']}"[:120],
                                  actor_id=AGENT_ACTOR, transport=transport or meta_transport, account=await account_for(db, conv) or {},
                                  order_update=True, extras=extras, pictures=shared_photos(payload))
        return await _finish(db, note, "sent" if record.get("delivery") == "accepted" else f"not_sent:{record.get('failure_reason') or record.get('delivery')}")
    except Exception as e:                      # a message that can't go (closed window, bad token) never breaks the order
        return await _finish(db, note, f"not_sent:{str(e)[:120]}")


async def _emailed(db, order: dict, text: str) -> bool:
    try:
        return await updates.by_email(db, order, text)
    except Exception as e:
        print(f"[Orders] email for {order['order_number']} failed: {type(e).__name__}: {e}", flush=True)
        return False


async def _late(db, order: dict, conv: dict, kind: str, payload: dict, text: str, dedupe: str) -> str:
    """More than 24 hours since the customer wrote: the approved WhatsApp message, else email, else say so."""
    from app.agents.inbox import labels
    from app.agents.inbox.accounts import account_for
    why = await labels.quiet(db, order["business_id"], conv)
    if labels.blocks(why, True):
        return f"not_sent:{why['text']}"
    via = (order.get("customer") or {}).get("updates_via") or ""
    amount = _money(payload["amount"], order["currency"]) if payload.get("amount") else ""
    try:
        record = None
        if conv.get("platform") == "whatsapp":
            record = await updates.by_whatsapp(db, order, conv, await account_for(db, conv) or {}, updates.which(kind, order, payload),
                                               amount, dedupe)
        elif via == update_route.WHATSAPP:              # an Instagram or Messenger buyer who chose WhatsApp for later updates
            record = await update_route.by_whatsapp_number(db, order, updates.which(kind, order, payload), amount, dedupe)
        if record and record.get("delivery") in ("accepted", "unknown"):      # unknown may have arrived: never say it twice
            return ("sent" if conv.get("platform") == "whatsapp" else "sent:whatsapp") if record["delivery"] == "accepted" else "not_sent:unknown"
    except Exception as e:
        print(f"[Orders] approved message for {order['order_number']} failed: {type(e).__name__}: {e}", flush=True)
    return "sent:email" if await _emailed(db, order, text) else "not_sent:window_closed"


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
