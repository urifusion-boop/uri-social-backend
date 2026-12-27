"""Jane turns buying intent into an order, and only the customer's own yes confirms it.

A draft order reserves nothing. Confirming needs the customer to accept a summary they have actually
been sent, and every price comes from the catalog, never from the model."""
from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Awaitable, Callable, Optional

from app.agents.catalog import ai_tools
from app.agents.catalog.items import list_variants
from app.agents.catalog.models import CatalogError, utcnow
from app.agents.checkout.links import ASKS, checkout_link
from app.agents.checkout.payments.flow import chat_details
from app.agents.orders import service
from app.agents.orders.indexes import ensure_indexes
from app.agents.orders.models import AWAITING_CUSTOMER, COMPLETED, CONFIRMED, DRAFT, FULFILLED, IN_PROGRESS, ORDERS, OrderError
from app.agents.orders.progress import in_words, stage, way

from . import choosing
from .business import wants_to_pay

Llm = Callable[[str, str], Awaitable[dict]]
SOURCE_ID = "catalog:order"
ACTOR = "jane"
PAY_ADDED = ("The account number, bank and exact amount for this order are added under your message automatically, so say they can pay "
             "with the details below. Never write an account number, bank or amount to transfer yourself, and don't give any other account. ")

_SYSTEM = """You read the customer's latest message in a sales chat and say whether they want to place an order.
Reply with JSON: {"intent": "none"|"browse"|"picked"|"order"|"accept"|"decline", "items": [{"name": str, "quantity": int, "option": str}]}
A good shop attendant finds out what the customer wants before writing an order, so keep these apart:
- browse: they want a kind of thing ("I need a bag", "do you have shoes?", "show me your perfumes", "something for my wife") but
  haven't picked one specific item from CATALOG_ITEMS, or what they said fits more than one item in CATALOG_ITEMS. items: [].
- picked: they chose one specific item from CATALOG_ITEMS (by its name, by a detail only it has, or by picking from items the shop
  just showed, e.g. "the black one", "the second one", "that one") or chose its size, colour or option, but haven't said to go
  ahead and order it. items: that item, with the option if they gave one.
- order: they clearly say to buy, book or order a specific item ("I'll take the tote", "order it for me", "I want 2 of the
  black backpack"), or say yes when the shop's last message offered to put the order together for an item. Use the names exactly
  as listed in CATALOG_ITEMS; quantity defaults to 1; option is a size, colour, plan variant or empty. A general word that fits
  several CATALOG_ITEMS ("a bag" when there are several bags) is browse, never order.
- accept: OPEN_ORDER is present and the customer clearly says yes to going ahead with exactly what OPEN_ORDER contains. A yes that goes with a different item, size or quantity than OPEN_ORDER is not accept.
- If OPEN_ORDER is present and the customer now clearly orders something different from it (another item, option or quantity), the intent is "order", and items lists everything they now want, using the recent conversation for any item or option they refer to as "it" or "that".
- decline: OPEN_ORDER is present (awaiting their yes, or already confirmed) and the customer says no, wants to cancel it, or never mind.
- accept applies only when OPEN_ORDER_STATE is awaiting_customer; a confirmed order needs no yes.
- received: DELIVERED_AWAITING_CONFIRMATION is present and the customer clearly says they got that order ("I've received it",
  "it came", "got it, thanks").
- not_received: DELIVERED_AWAITING_CONFIRMATION is present and the customer clearly says that order has NOT reached them
  ("I haven't got it", "nothing came", "the rider never came").
- none: anything else, including questions about the shop, delivery or payment, and "maybe". When unsure between browse and
  picked, browse; between picked and order, picked; otherwise none."""


def _text(order: dict) -> str:
    """The order as Jane reads it back: items and what they come to. Delivery and the processing fee are added on the
    order page, the one place a customer sees them, so they are never spelled out in the chat."""
    lines = "; ".join(f"{x['quantity']} x {x['snapshot']['name']}" + (f" ({x['snapshot']['variant']})" if x["snapshot"].get("variant") else "")
                      + f" at {ai_tools.money(x['unit_amount'] / 100, order['currency'])}" for x in order["lines"])
    items = order["subtotal"] - order["discount_total"]
    extra = " (delivery and any other charges are added on the order page)" if order["total"] != items else ""
    return f"{lines}. Items total {ai_tools.money(items / 100, order['currency'])}{extra}."


def _source(text: str, label: str = "Order", event: str = "", link: str = "", pay: str = "", button: str = "") -> dict:
    return {"id": SOURCE_ID, "label": f"Catalog · {label}", "text": text, "approved": True, "price_or_stock": False,
            **({"event": event} if event else {}), **({"checkout_link": link} if link else {}),
            **({"pay_details": pay} if pay else {}), **({"link_label": button} if link and button else {})}


async def open_order(db, workspace_id: str, conversation_id: str) -> Optional[dict]:
    return await db[ORDERS].find_one({"business_id": workspace_id, "source": "onebox", "source_ref": conversation_id,
                                      "status": {"$in": [DRAFT, AWAITING_CUSTOMER, CONFIRMED]}, "payment_status": {"$ne": "paid"}},
                                     sort=[("created_at", -1)])


def _naive(at):
    return at.replace(tzinfo=None) if at is not None and at.tzinfo else at


def _seen_summary(order: dict, history: list[dict]) -> bool:
    since = _naive(order.get("awaiting_at"))
    return bool(since) and any(m["direction"] == "outbound" and m.get("received_at") and _naive(m["received_at"]) >= since
                               for m in history)


def bought_by_link(item: dict) -> bool:
    """The business sells this through its own link (a sign-up page, checkout or booking page)."""
    return item.get("order_via") == "link" and bool(item.get("order_link"))


def _by_link(items: list[dict]) -> str:
    named = "; ".join(f"{i['name']}: {i['order_link']}" for i in items)
    return (f"BOUGHT THROUGH A LINK, NOT IN THIS CHAT: {named}. Share the link for what they want and say in a sentence what "
            "to do there. No order is taken here: do not read back a total, ask them to reply yes, or say anything is ordered, "
            "confirmed or reserved.")


async def _resolve(db, workspace_id: str, entry: dict) -> tuple[Optional[dict], str]:
    query = f"{entry.get('name', '')} {entry.get('option', '')}".strip()
    found = await ai_tools.search(db, workspace_id, query, 1)
    if not found:
        return None, f"I couldn't match '{entry.get('name', '')}' to anything in the catalog"
    item = found[0]
    if bought_by_link(item):
        return {"by_link": item}, ""
    variants = [v for v in await list_variants(db, workspace_id, item["_id"]) if v["status"] == "active"]
    variant = await ai_tools._variant_named(db, workspace_id, item, query) if variants else None
    if variants and item["availability_type"] == "quantity" and not variant:
        return None, f"{item['name']} comes in options ({', '.join(v['name'] for v in variants[:6])}); ask which one they want"
    qty = entry.get("quantity") if isinstance(entry.get("quantity"), int) and entry["quantity"] > 0 else 1
    return {"catalog_item_id": item["_id"], "variant_id": variant["_id"] if variant else None, "quantity": min(qty, 50)}, ""


async def _start(db, workspace_id: str, conv: dict, conversation_id: str, entries: list, message_id: str,
                 replacing: Optional[dict] = None) -> list[dict]:
    lines, problems, linked = [], [], []
    for entry in entries[:10]:
        line, problem = await _resolve(db, workspace_id, entry)
        if line and "by_link" in line:
            linked.append(line["by_link"])
        else:
            (lines.append(line) if line else problems.append(problem))
    if linked and not lines and not problems:
        kept = (f" OPEN ORDER {replacing['order_number']} ({_text(replacing)}) is unchanged." if replacing else "")
        return [_source(_by_link(linked) + kept, "How to buy")]
    extra = [_source(_by_link(linked), "How to buy")] if linked else []
    if problems or not lines:
        kept = (f" OPEN ORDER {replacing['order_number']} ({_text(replacing)}) is unchanged and still not confirmed; "
                "do not treat a yes as confirming it unless the customer means that order.") if replacing else ""
        return [_source("ORDER NOT STARTED: " + "; ".join(problems or ["nothing to order was identified"]) +
                        ". Ask the customer for what is missing. Do not say an order was made." + kept)] + extra
    try:
        order = await service.create_order(db, workspace_id, {
            "source": "onebox", "source_ref": conversation_id, "items": lines,
            "customer": {"name": conv.get("display_name", ""), "channel": conv.get("platform", "")}}, ACTOR,
            idempotency_key=f"onebox:{message_id}")
        order = await service.send_quote(db, workspace_id, order["_id"], ACTOR)
    except OrderError as e:
        return [_source(f"ORDER NOT STARTED: {e.detail} Do not say an order was made; offer alternatives or say the team will follow up.")] + extra
    await db[ORDERS].update_one({"_id": order["_id"]}, {"$set": {"awaiting_at": ai_tools.utcnow()}})
    swapped = ""
    if replacing:
        try:
            await service.cancel(db, workspace_id, replacing["_id"], "Customer changed the order", ACTOR, "customer")
            swapped = f" This replaces {replacing['order_number']} ({_text(replacing)}), which was cancelled because they changed the order."
        except OrderError:
            swapped = ""
    link = checkout_link(order)
    return [_source(f"ORDER SUMMARY {order['order_number']} (not confirmed yet, nothing is held or paid): {_text(order)}{swapped} "
                    + (("Read this back to the customer. Their checkout link is added under your message automatically, so never write a link "
                        "yourself: say they can finish the order there, or reply yes here to confirm. ") if link else
                       "Read this back to the customer and ask them to reply yes to confirm. ")
                    + "Do not say it is booked or reserved.", link=link, button="Check out")] + extra


async def _accept(db, workspace_id: str, order: dict) -> list[dict]:
    try:
        if order.get("code"):
            from app.agents.checkout.service import code_still_good
            order = await code_still_good(db, order)
        done = await service.confirm(db, workspace_id, order["_id"], True, ACTOR)
    except OrderError as e:
        return [_source(f"ORDER {order['order_number']} COULD NOT BE CONFIRMED: {e.detail} Nothing is reserved. "
                        "Apologise, offer alternatives, and say the team will follow up. Do not say it is booked.")]
    link, pay = checkout_link(done), await chat_details(db, done)
    return [_source(f"ORDER {done['order_number']} CONFIRMED and the items are held for the customer: {_text(done)} "
                    "Payment has NOT been received yet. Thank them, say the order is confirmed, then give the next step: "
                    + (PAY_ADDED if pay else "if a link source is where customers sign up or pay for this, share it; either way say the team "
                       "will send the payment details here. ")
                    + ("Their order link is added under your message automatically, so never write it yourself: say that is where they "
                       "add their name and delivery address. " if link else "")
                    + "Do not say it is paid.", event="order_confirmed", link=link, pay=pay)]


_ABOUT_ORDER = re.compile(r"\b(order(ed)?|package|parcel|deliver(y|ed|ies)?|rider|dispatch|track(ing)?|arriv\w*|reach(ed)?|ship\w*|pick ?up|"
                          r"return|refund|exchange|damaged|broken|wrong (item|size|colou?r|one)|waybill|where is (it|my)|not (seen|received|gotten)|"
                          r"(haven't|never|yet to) (seen|receiv\w+|gotten|get))\b", re.I)
_BACK = re.compile(r"\b(return|refund|exchange|damaged|broken|wrong (item|size|colou?r|one))\b", re.I)
RECENT = timedelta(days=30)


async def _bought(db, workspace_id: str, conversation_id: str, text: str) -> list[dict]:
    """The order they already paid for or that is being delivered, when that is what they are asking about."""
    if not _ABOUT_ORDER.search(text or ""):
        return []
    order = await db[ORDERS].find_one(
        {"business_id": workspace_id, "source": "onebox", "source_ref": conversation_id, "updated_at": {"$gte": utcnow() - RECENT},
         "$or": [{"status": {"$in": [IN_PROGRESS, COMPLETED]}}, {"status": CONFIRMED, "payment_status": "paid"}]}, sort=[("created_at", -1)])
    if not order:
        return []
    link = checkout_link(order)
    says = (f"THE CUSTOMER'S ORDER {order['order_number']}: {_text(order)} Where it is now: {in_words(order)}. Say only this about where it is. "
            "Never guess a time, a day or where the rider is; if they need more than this, say the team will check and reply here. ")
    if order.get("delivery_note") and order["status"] != COMPLETED:
        says += f"The shop's note about the delivery, which you may pass on: {order['delivery_note']}. "
    if _BACK.search(text):
        says += ("Never approve or promise a return, exchange or refund: the team decides. " + (
            "They can ask for the return on their order page and see the answer there. " if link and stage(order) == FULFILLED and way(order) != "service" else ""))
    return [_source(says + ("Their order link is added under your message automatically; never write it yourself." if link else ""), link=link)]


async def step(db, workspace_id: str, conv: dict, conversation_id: str, text: str, history: list[dict],
               message_id: str, llm: Llm) -> list[dict]:
    """Sources describing what just happened to the customer's order, for the reply to state faithfully."""
    await ensure_indexes(db)
    order = await open_order(db, workspace_id, conversation_id)
    recent = " ".join(m["text"] for m in history[-4:] if m["direction"] == "inbound")
    try:
        candidates = [i["name"] for i in await ai_tools.search(db, workspace_id, f"{recent} {text}", 8)]
        if not candidates:          # "black", after the shop asked which colour of the backpack it just named
            candidates = [i["name"] for i in await ai_tools.search(db, workspace_id, f"{choosing.jane_last(history)} {text}", 8)]
    except CatalogError:
        candidates = []
    bought = await _bought(db, workspace_id, conversation_id, text) if not order else []
    from app.agents.orders import receipt
    waiting_receipt = await db[ORDERS].find_one({"business_id": workspace_id, "source": "onebox", "source_ref": conversation_id,
                                                 "status": IN_PROGRESS, f"{receipt.FIELD}.state": {"$in": [receipt.WAITING, receipt.DISPUTED]}},
                                                sort=[("updated_at", -1)])
    if not candidates and not order and not waiting_receipt:
        return bought
    data = await llm(_SYSTEM, json.dumps({
        "message": text, "recent_conversation": [{"from": m["direction"], "text": m["text"]} for m in history[-6:]],
        "CATALOG_ITEMS": candidates, "OPEN_ORDER": _text(order) if order and order["status"] in (AWAITING_CUSTOMER, CONFIRMED) else None,
        "OPEN_ORDER_STATE": order["status"] if order else None,
        "DELIVERED_AWAITING_CONFIRMATION": f"{waiting_receipt['order_number']}: {_text(waiting_receipt)}" if waiting_receipt else None}))
    intent = str(data.get("intent") or "none")
    if intent in ("received", "not_received") and waiting_receipt:
        try:
            if intent == "received":
                await receipt.confirm(db, waiting_receipt, receipt.BY_CHAT, ACTOR)
                return [_source(f"ORDER {waiting_receipt['order_number']} is now confirmed as received by the customer. Thank them "
                                "warmly in a sentence; a separate thank-you was not sent.", event="receipt_confirmed")]
            await receipt.dispute(db, waiting_receipt, text, ACTOR)
            return [_source(f"The customer says ORDER {waiting_receipt['order_number']} hasn't reached them. The shop has been told. "
                            "Say sorry, say the shop will check with the rider and sort it out with them here. Never promise a refund, "
                            "a time, or say where it is.")]
        except OrderError:
            pass
    if intent == "accept" and order and order["status"] == AWAITING_CUSTOMER and _seen_summary(order, history):
        return await _accept(db, workspace_id, order)
    if intent == "decline" and order and order["status"] in (DRAFT, AWAITING_CUSTOMER):
        await service.cancel(db, workspace_id, order["_id"], "Customer declined", ACTOR, "customer")
        return [_source(f"ORDER {order['order_number']} CANCELLED at the customer's request. Nothing was held or charged.")]
    if intent == "decline" and order and order["status"] == CONFIRMED:
        if order["paid_amount"] > 0:
            return [_source(f"ORDER {order['order_number']} already has a payment on it, so it was NOT cancelled. Tell the customer "
                            "the team will review the cancellation and any refund and reply here. Do not promise a refund or say it is cancelled.")]
        await service.cancel(db, workspace_id, order["_id"], "Customer cancelled", ACTOR, "customer")
        return [_source(f"ORDER {order['order_number']} CANCELLED at the customer's request. The items are released and nothing was charged.")]
    waiting = order if order and order["status"] == AWAITING_CUSTOMER else None
    kept = (f" OPEN ORDER {waiting['order_number']} ({_text(waiting)}) is unchanged and still not confirmed; do not treat a yes "
            "as confirming it unless the customer means that order.") if waiting else ""
    words, last = choosing.their_words(text, history), choosing.jane_last(history)
    if intent in ("picked", "order"):
        entries = [e for e in (data.get("items") or [])[:10] if isinstance(e, dict)]
        found_for = [await ai_tools.search(db, workspace_id, f"{e.get('name', '')} {e.get('option', '')}".strip(), 1) for e in entries]
        ordered = frozenset(f[0]["_id"] for f in found_for if f)
        named = []
        for entry, found in zip(entries, found_for):
            if found and await choosing.unclear(db, workspace_id, found[0], text, words, last, ordered - {found[0]["_id"]}):
                return (await choosing.choose_first(db, workspace_id, words, kept)) or [_source(
                    "ORDER NOT STARTED: it isn't clear which item they mean. Ask which one they'd like. " + choosing.NOT_YET + kept)]
            named.append((found[0] if found else None, entry))
        if intent == "picked":
            if not named or any(i is None for i, _ in named):
                intent = "browse"
            elif all(bought_by_link(i) for i, _ in named):
                intent = "order"                    # shares the buying link; no order is taken in the chat
            else:
                out = []
                for item, entry in named:
                    if not bought_by_link(item):
                        out += await choosing.picked(db, workspace_id, item, f"{entry.get('option', '')} {text}")
                return out + ([_source(kept.strip())] if kept else [])
    if intent == "browse":
        return (await choosing.choose_first(db, workspace_id, words, kept)) or bought
    if intent == "order":
        return await _start(db, workspace_id, conv, conversation_id, data.get("items") or [], message_id, waiting)
    if order and order["status"] == AWAITING_CUSTOMER:
        link = checkout_link(order) if ASKS.search(text) else ""
        return [_source(f"OPEN ORDER {order['order_number']} awaiting the customer's yes: {_text(order)}"
                        + (" Their checkout link is added under your message automatically; never write it yourself." if link else ""), link=link, button="Check out")]
    if order and order["status"] == CONFIRMED:
        link = checkout_link(order) if ASKS.search(text) else ""
        pay = await chat_details(db, order) if wants_to_pay(text) else ""
        return [_source(f"ORDER {order['order_number']} is confirmed, payment status: {order['payment_status']}. {PAY_ADDED if pay else ''}"
                        + (" Their order link is added under your message automatically; never write it yourself." if link else ""), link=link, pay=pay)]
    if bought:
        return bought
    if intent == "accept":
        return [_source("NO ORDER EXISTS for this conversation yet, so there is nothing to confirm. Never say an order is placed, "
                        "confirmed or being processed; ask the customer exactly what they want to order.")]
    return []
