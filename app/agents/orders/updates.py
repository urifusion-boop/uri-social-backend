"""Order updates once the chat has gone quiet.

Meta lets a business write freely for 24 hours after the customer's last message. After that WhatsApp only
delivers messages Meta has approved for that business's own number, so Uri writes them, the business submits
them once with one tap, and an update goes out as the approved message when the window has closed. Instagram
and Messenger have nothing like it that we can rely on, so there, and wherever WhatsApp can't deliver, the
update goes by email when the customer left one. Never a trick around the 24 hours."""
from __future__ import annotations

import html
import os
import re
from datetime import timedelta
from typing import Any, Optional

import httpx

from app.agents.catalog.models import utcnow

SETTINGS = "order_update_settings"
LANGUAGE = "en"
FRESH = timedelta(minutes=30)
_BUTTON = "See your order"

# What each update says. {{1}} the customer's name, {{2}} the order number, {{3}} an amount.
# Meta refuses a message that starts or ends with a blank, or that reads like an advert.
TEMPLATES: dict[str, str] = {
    "paid": "Hi {{1}}, we've received your payment for order {{2}}. Thank you! We'll update you as it's prepared.",
    "packed": "Hi {{1}}, your order {{2}} is packed and will be on its way soon.",
    "ready": "Hi {{1}}, your order {{2}} is ready to pick up. Reply here if you need the address.",
    "on_the_way": "Hi {{1}}, your order {{2}} is on its way. Please keep your phone close so the rider can reach you.",
    "delivered": "Hi {{1}}, your order {{2}} is complete. Reply here if anything isn't right.",
    "delivery_failed": "Hi {{1}}, there was a problem delivering your order {{2}}. Reply here so we can sort it out.",
    "cancelled": "Hi {{1}}, your order {{2}} has been cancelled. Reply here if you have any questions.",
    "refund_sent": "Hi {{1}}, for your order {{2}} we've sent a refund of {{3}}. Your bank may take a little time to show it.",
    "return_approved": "Hi {{1}}, your return for order {{2}} is approved. Reply here and we'll arrange it with you.",
    "return_declined": "Hi {{1}}, we couldn't accept the return for order {{2}}. Reply here if you'd like to talk about it.",
    "return_received": "Hi {{1}}, we've received the return for order {{2}}. We'll check it and message you.",
}
_EXAMPLE = ["Ada", "ORD-00012", "₦45,000"]


def which(kind: str, order: dict, payload: dict) -> str:
    """The approved message that says the same as this update, "" when there is none."""
    status = payload.get("status")
    if kind == "payment_status_changed":
        return "paid" if order["payment_status"] == "paid" else ""
    if kind == "fulfilment_updated":
        from .progress import way
        return {"packed": "ready" if way(order) == "pickup" else "packed", "on_the_way": "on_the_way", "fulfilled": "delivered",
                "delivery_failed": "delivery_failed"}.get(status, "")
    if kind == "receipt_asked":
        return "delivered"              # the approved "Reply here if anything isn't right" message; the reply reopens the chat
    if kind == "cancelled":
        return "cancelled"
    if kind == "refund_status_changed":
        return "refund_sent" if status == "completed" else ""
    if kind == "return_status_changed":
        return {"approved": "return_approved", "rejected": "return_declined", "received": "return_received"}.get(status, "")
    return ""


def _web() -> str:
    from app.core.config import settings
    return (settings.WEB_APP_URL or "").strip("'\" ").rstrip("/")


def template_name(key: str) -> str:
    """The button's web address is part of what Meta approves, so staging and prod each have their own."""
    test = os.getenv("APP_ENV", "").lower() in ("development", "dev")
    return f"uri_order_{key}_v1" + ("_test" if test else "")


def _wanted(key: str) -> dict:
    body = TEMPLATES[key]
    blanks = body.count("{{")
    parts: list[dict[str, Any]] = [{"type": "BODY", "text": body, "example": {"body_text": [_EXAMPLE[:blanks]]}}]
    if _web():
        parts.append({"type": "BUTTONS", "buttons": [{"type": "URL", "text": _BUTTON, "url": f"{_web()}/order/?t={{{{1}}}}",
                                                      "example": ["k3Jd82LmQx"]}]})
    return {"name": template_name(key), "language": LANGUAGE, "category": "UTILITY", "components": parts}


# ── the business's side ──────────────────────────────────────────────────────

async def _numbers(db, business_id: str) -> list[dict]:
    from app.agents.inbox.entities import CHANNEL_ACCOUNTS
    rows = await db[CHANNEL_ACCOUNTS].find({"workspace_id": business_id, "platform": "whatsapp"}).to_list(20)
    return [r for r in rows if r.get("waba_id") and r.get("access_token")]


async def _at_meta(account: dict) -> dict[str, dict]:
    """{our key: {status, reason, id}} for this WhatsApp account, whatever Meta has decided so far."""
    from app.agents.inbox.whatsapp import TIMEOUT, _call
    names = {template_name(k): k for k in TEMPLATES}
    out: dict[str, dict] = {}
    params: dict[str, Any] = {"fields": "name,language,status,rejected_reason,category", "limit": 200}
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        for _ in range(5):
            body = await _call(client, "GET", f"{account['waba_id']}/message_templates", account["access_token"], params=params)
            for t in body.get("data") or []:
                if t.get("name") in names and t.get("language") == LANGUAGE:
                    why = str(t.get("rejected_reason") or "")
                    out[names[t["name"]]] = {"status": str(t.get("status") or "").lower(), "reason": "" if why in ("", "NONE") else why,
                                             "category": str(t.get("category") or "").lower()}
            after = ((body.get("paging") or {}).get("cursors") or {}).get("after")
            if not after or not (body.get("paging") or {}).get("next"):
                break
            params["after"] = after
    return out


async def _submit(account: dict, key: str) -> dict:
    from app.agents.inbox.whatsapp import TIMEOUT, _call
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        body = await _call(client, "POST", f"{account['waba_id']}/message_templates", account["access_token"], json=_wanted(key))
    return {"status": str(body.get("status") or "pending").lower(), "reason": "", "category": str(body.get("category") or "utility").lower()}


async def _saved(db, business_id: str) -> dict:
    return await db[SETTINGS].find_one({"_id": business_id}) or {"_id": business_id, "on": False, "accounts": {}}


async def _refresh(db, business_id: str, account: dict) -> dict[str, dict]:
    found = await _at_meta(account)
    await db[SETTINGS].update_one({"_id": business_id}, {"$set": {
        f"accounts.{account['waba_id']}": {"templates": found, "checked_at": utcnow()}}}, upsert=True)
    return found


def _state(row: Optional[dict]) -> str:
    return {"approved": "approved", "pending": "waiting", "in_appeal": "waiting", "": "not_sent"}.get((row or {}).get("status", ""), "refused")


async def view(db, business_id: str, can_edit: bool, refresh: bool = True) -> dict:
    """Each update in plain words with where it stands. Several numbers under one account share one answer; with
    several accounts, an update counts as approved only when every one has it."""
    numbers = await _numbers(db, business_id)
    accounts = list({n["waba_id"]: n for n in numbers}.values())
    problem, seen = "", []
    saved = await _saved(db, business_id)
    for account in accounts:
        kept = (saved.get("accounts") or {}).get(account["waba_id"]) or {}
        if refresh:
            try:
                kept = {"templates": await _refresh(db, business_id, account)}
            except Exception as e:
                problem = _plain(e)
        seen.append(kept.get("templates") or {})
    rank = ("refused", "not_sent", "waiting", "approved")
    updates = [{"key": k, "text": _sample(k), "state": min((_state(s.get(k)) for s in seen), key=rank.index) if seen else "not_sent",
                "reason": next((s[k]["reason"] for s in seen if (s.get(k) or {}).get("reason")), "")} for k in TEMPLATES]
    return {"connected": bool(accounts), "numbers": [n.get("display_phone_number") or n.get("name") or "" for n in numbers],
            "on": bool(saved.get("on")), "updates": updates, "problem": problem, "can_edit": can_edit}


def _sample(key: str) -> str:
    text = TEMPLATES[key]
    for i, word in enumerate(_EXAMPLE, 1):
        text = text.replace("{{%d}}" % i, word)
    return text


def _plain(e: Exception) -> str:
    from app.agents.inbox.whatsapp import WhatsAppConnectError
    if not isinstance(e, WhatsAppConnectError):
        return "Meta didn't answer. Try again in a minute."
    said = str(e)
    if re.search(r"permission|not authorized|access token|session", said, re.I):
        return "Meta didn't let Uri do this for your number. Reconnect WhatsApp in Settings, Connections, then try again."
    return f"Meta said: {said}"


async def switch(db, business_id: str, on: bool, actor: str) -> dict:
    """On: sends Meta whatever this business hasn't submitted yet. Off: nothing more goes out after 24 hours."""
    problem = ""
    if on:
        accounts = list({n["waba_id"]: n for n in await _numbers(db, business_id)}.values())
        if not accounts:
            from .models import OrderError
            raise OrderError("Connect WhatsApp first.", 409, "not_connected")
        for account in accounts:
            try:
                have = await _refresh(db, business_id, account)
            except Exception as e:
                problem = _plain(e)
                continue
            for key in TEMPLATES:
                if key in have:
                    continue
                try:
                    have[key] = await _submit(account, key)
                except Exception as e:
                    problem = _plain(e)
                    print(f"[Orders] {template_name(key)} not submitted for {business_id}: {problem}", flush=True)
            await db[SETTINGS].update_one({"_id": business_id}, {"$set": {
                f"accounts.{account['waba_id']}": {"templates": have, "checked_at": utcnow()}}}, upsert=True)
        rows = ((await _saved(db, business_id)).get("accounts") or {}).values()
        on = any(a.get("templates") for a in rows)              # nothing reached Meta: it isn't on
    await db[SETTINGS].update_one({"_id": business_id}, {"$set": {"on": on, "changed_by": actor, "changed_at": utcnow()}}, upsert=True)
    out = await view(db, business_id, True, refresh=False)
    return {**out, "problem": problem or out["problem"]}


# ── sending one ──────────────────────────────────────────────────────────────

async def _approved(db, business_id: str, account: dict, key: str) -> bool:
    saved = await _saved(db, business_id)
    if not saved.get("on"):
        return False
    kept = (saved.get("accounts") or {}).get(account.get("waba_id")) or {}
    at = kept.get("checked_at")
    if not at or utcnow() - at > FRESH:
        try:
            kept = {"templates": await _refresh(db, business_id, account)}
        except Exception as e:                                  # Meta is busy: go by what it last said
            print(f"[Orders] approved messages not checked for {business_id}: {type(e).__name__}", flush=True)
    return ((kept.get("templates") or {}).get(key) or {}).get("status") == "approved"


def _one_line(value: str, most: int = 60) -> str:
    """WhatsApp refuses a blank with a line break, a tab or a run of spaces in it."""
    return re.sub(r"\s+", " ", value or "").strip()[:most]


async def by_whatsapp(db, order: dict, conv: dict, account: dict, key: str, amount: str, dedupe: str, sender=None) -> Optional[dict]:
    """The approved message in the customer's own WhatsApp chat, or None when there isn't one to send."""
    if not key or not account or not await _approved(db, order["business_id"], account, key):
        return None
    from app.agents.inbox import whatsapp
    from app.agents.inbox.agent import AGENT_ACTOR
    from app.agents.inbox.send import send_reply
    first = _one_line((order["customer"].get("name") or "").split(" ")[0], 30) or "there"
    params = [first, order["order_number"], _one_line(amount) or "your money"][:TEMPLATES[key].count("{{")]
    text = TEMPLATES[key]
    for i, p in enumerate(params, 1):
        text = text.replace("{{%d}}" % i, p)

    async def transport(conv_, account_, text_):
        return await (sender or whatsapp.send_template)(account_, conv_.get("external_thread_id") or "", template_name(key), LANGUAGE, params,
                                                        order["public_token"] if _web() else "")
    return await send_reply(db, order["business_id"], str(conv["_id"]), text, idempotency_key=f"late:{dedupe}"[:120], actor_id=AGENT_ACTOR,
                            transport=transport, account=account, template=True, order_update=True)


async def by_email(db, order: dict, text: str) -> bool:
    to = (order["customer"].get("email") or "").strip()
    if not to:
        return False
    from app.agents.checkout.links import checkout_link
    from app.agents.checkout.service import _shop
    from app.services.EmailService import email_service
    shop, link = (await _shop(db, order["business_id"]))["name"], checkout_link(order)
    # This mailbox isn't read, so nothing in it may say "reply here"; the button stands in for the link.
    said = [p for p in re.split(r"(?<=[.!?:])\s+", text.replace(link, "") if link else text) if p and not re.search(r"\bhere\b", p)]
    words = html.escape(" ".join(said))
    reach = "To reach them, write in the chat where you ordered." if order.get("source") == "onebox" else "To reach them, contact them directly."
    button = (f'<p style="margin:20px 0"><a href="{html.escape(link)}" style="background:#C2185B;color:#fff;padding:12px 20px;border-radius:10px;'
              f'text-decoration:none;font-weight:700">{_BUTTON}</a></p>') if link else ""
    body = (f'<div style="font-family:Arial,sans-serif;font-size:16px;color:#1d1a1e;line-height:1.5;max-width:520px;margin:0 auto;padding:20px">'
            f'<p style="font-weight:700;margin:0 0 12px">{html.escape(shop)}</p><p>{words}</p>{button}'
            f'<p style="color:#6d6572;font-size:13px">You get this because you ordered from {html.escape(shop)}. '
            f"{reach} This mailbox isn't read.</p></div>")
    subject = re.sub(r"[\r\n]+", " ", f"Your order {order['order_number']} from {shop}")
    return bool(await email_service.send_raw_email(to_email=to, subject=subject, html_body=body))
