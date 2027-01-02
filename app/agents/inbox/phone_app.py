"""
Unified Inbox — what happens in the WhatsApp Business app on the business's phone.

A number connected with "keep using the WhatsApp Business app" is used in two places. Meta sends what
happens on the phone as three separate events, and without them Jane answers people the owner is
already talking to:
- smb_message_echoes: the owner replied from the phone. Stored as a person's reply, so Jane steps back;
- smb_app_state_sync: a contact was saved, edited or removed. Only the number and name are kept;
- history: past chats, sent once after connecting. Only WHO was chatted with is kept, never what was said.

The Meta app must be signed up for these three fields; until then nothing here runs.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Iterator, Optional

import httpx

from . import labels, team_topics
from .entities import CONVERSATIONS, IDENTITIES, MESSAGES, Delivery, Direction, Kind, Platform, now
from .whatsapp import OBJECT, _text_of, _ts

FIELDS = ("smb_message_echoes", "smb_app_state_sync", "history")
# The app's own greeting and away messages come back as echoes too. Nobody reads a message and types
# an answer this fast, so those don't count as the owner joining the chat.
TOO_FAST = timedelta(seconds=8)
# A first-contact greeting is sent by Meta's own servers to a customer's opening message, but
# echo/network latency can push it well past TOO_FAST (16s seen in production) — long enough to be
# read as the owner replying, which wrongly steps Jane back for the whole conversation. When the
# business has not written in this chat for a day, a reply that still lands within this window is
# that greeting, not a person: a genuine reply later in a live chat is untouched and still steps
# Jane back.
GREETING_WINDOW = timedelta(seconds=45)
GREETING_QUIET = timedelta(hours=24)


def changes(payload: dict) -> Iterator[tuple[str, str, dict]]:
    """(field, phone_number_id, value) for each phone-app change in a delivery."""
    if payload.get("object") != OBJECT:
        return
    for entry in payload.get("entry") or []:
        for ch in entry.get("changes") or []:
            v = ch.get("value") or {}
            number_id = str((v.get("metadata") or {}).get("phone_number_id") or "")
            if ch.get("field") in FIELDS and number_id:
                yield ch["field"], number_id, v


def is_history(payload: dict) -> bool:
    return any(field == "history" for field, _, _ in changes(payload))


async def apply(db, payload: dict, account_for_event) -> int:
    """Handle every phone-app change in a delivery. Returns how many were for a connected number."""
    matched = 0
    for field, number_id, value in changes(payload):
        account = await account_for_event(db, number_id)
        if not account:
            continue
        matched += 1
        ws = account["workspace_id"]
        if field == "smb_message_echoes":
            for m in value.get("message_echoes") or []:
                await record_reply(db, account, m)
        elif field == "smb_app_state_sync":
            for item in value.get("state_sync") or []:
                c = item.get("contact") or {}
                if item.get("type") == "contact" and c.get("phone_number"):
                    gone = item.get("action") == "remove"
                    name = str(c.get("full_name") or c.get("first_name") or "").strip()[:80]
                    await labels.note_person(db, ws, c["phone_number"], saved=not gone, **({"name": name} if name else {}))
        else:
            own = labels.phone((value.get("metadata") or {}).get("display_phone_number"))
            for part in value.get("history") or []:
                for thread in part.get("threads") or []:
                    # Someone the business itself wrote to, not everyone who ever messaged it.
                    if thread.get("id") and any(labels.phone(m.get("from")) == own for m in thread.get("messages") or []):
                        await labels.note_person(db, ws, thread["id"], chatted=True)
    return matched


async def record_reply(db, account: dict, m: dict) -> Optional[str]:
    """Store a reply the owner typed on the phone, once."""
    ws, to, mid = account["workspace_id"], str(m.get("to") or ""), str(m.get("id") or "")
    if not (to and mid) or m.get("type") in ("revoke", "edit", "reaction"):
        return None
    if await db[MESSAGES].find_one({"workspace_id": ws, "provider_message_id": mid}, {"_id": 1}):
        return None
    at = _ts(m.get("timestamp")) or now()
    platform = Platform.WHATSAPP.value
    ident = await db[IDENTITIES].find_one_and_update(
        {"workspace_id": ws, "platform": platform, "external_user_id": to},
        {"$setOnInsert": {"workspace_id": ws, "platform": platform, "external_user_id": to, "first_seen_at": now()}},
        upsert=True, return_document=True)
    if not ident.get("display_name"):
        person = await db[labels.PEOPLE].find_one({"workspace_id": ws, "phone": to}) or {}
        await db[IDENTITIES].update_one({"_id": ident["_id"]}, {"$set": {"display_name": person.get("name") or f"+{to}"}})
    key = {"workspace_id": ws, "platform": platform, "kind": Kind.DM.value, "external_thread_id": to}
    conv = await db[CONVERSATIONS].find_one(key)
    if not conv:
        tags = await labels.starting_labels(db, ws, platform, to, False)
        conv = await db[CONVERSATIONS].find_one_and_update(
            key, {"$setOnInsert": {**key, "contact_identity_id": str(ident["_id"]), "status": "open", "assignee_id": "",
                                   "tags": tags, "channel_account_id": str(account["_id"]),
                                   "channel_external_id": str(account.get("external_account_id") or ""),
                                   "created_at": now()}}, upsert=True, return_document=True)
    cid = str(conv["_id"])
    last = await db[MESSAGES].find({"workspace_id": ws, "conversation_id": cid, "direction": Direction.INBOUND.value}) \
        .sort("received_at", -1).limit(1).to_list(1)
    asked = _aware((last[0].get("provider_timestamp") or last[0].get("received_at")) if last else None)
    gap = (at - asked) if asked else None
    automatic = bool(gap is not None and timedelta(0) <= gap < TOO_FAST)
    if not automatic and gap is not None and timedelta(0) <= gap < GREETING_WINDOW:
        # Slower than TOO_FAST but still within the greeting window: the app's greeting, unless a PERSON
        # has written here in the last day (then it's the owner carrying on a live chat). Jane's own
        # sends and earlier auto-greetings don't count — Meta sends the greeting regardless of them.
        recent_person = await db[MESSAGES].find_one(
            {"workspace_id": ws, "conversation_id": cid, "direction": Direction.OUTBOUND.value,
             "actor_id": {"$ne": labels.AGENT_ACTOR}, "automatic": {"$ne": True},
             "received_at": {"$gt": at - GREETING_QUIET}}, {"_id": 1})
        automatic = recent_person is None
    kind = m.get("type") if m.get("type") in ("image", "video", "audio", "document", "sticker") else ""
    media = m.get(kind) or {}
    doc = {
        "workspace_id": ws, "conversation_id": cid, "contact_identity_id": str(ident["_id"]),
        "provider_message_id": mid, "direction": Direction.OUTBOUND.value, "text": _text_of(m),
        "attachments": [{"type": kind, "media_id": media.get("id"), "mime_type": media.get("mime_type"),
                         **({"filename": media["filename"]} if media.get("filename") else {})}] if kind else [],
        "parent_id": "", "provider_timestamp": at, "received_at": now(), "delivery": Delivery.ACCEPTED.value,
        "actor_id": labels.PHONE_ACTOR, "automatic": automatic,
    }
    try:
        res = await db[MESSAGES].insert_one(doc)
    except Exception as e:                      # a retry got here first
        print(f"[Inbox] phone reply {mid} already stored: {type(e).__name__}", flush=True)
        return None
    changed: dict = {"last_activity_at": at}
    if not automatic:                           # a person has it: nothing is waiting on the team any more
        changed.update(needs_human=False, handoff_reason="", handover=None, ai_suggestion=None)
        changed[team_topics.FIELD] = team_topics.team_replied(conv, doc["text"])
    await db[CONVERSATIONS].update_one({"_id": conv["_id"]}, {"$set": changed})
    return str(res.inserted_id)


def _aware(at):
    if not isinstance(at, datetime):
        return None
    return at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at


# ── Asking Meta for the phone's contacts and past chats ──────────────────────

async def signed_up() -> bool:
    """Is the Meta app signed up for the phone-app events? The sync below can be asked for only once
    per connection, so it must not be spent while nobody is listening."""
    from app.core.config import settings
    from .whatsapp import TIMEOUT, _graph
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            r = await client.get(f"{_graph()}/{settings.META_APP_ID}/subscriptions", params={
                "access_token": f"{settings.META_APP_ID}|{settings.META_APP_SECRET}"})
        for row in r.json().get("data") or []:
            if row.get("object") == OBJECT:
                names = {f.get("name") for f in row.get("fields") or []}
                return set(FIELDS) <= names
    except Exception as e:
        print(f"[WhatsApp] couldn't read the app's event list: {type(e).__name__}", flush=True)
    return False


async def ask_for_contacts(phone_number_id: str, token: str) -> dict:
    """Start the one-time sync after connecting. Never raises: connecting must not fail over it."""
    from .whatsapp import TIMEOUT, _call
    if not await signed_up():
        return {"asked": False, "why": "not_signed_up"}
    out: dict = {"asked": True, "at": now()}
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        for sync in ("smb_app_state_sync", "history"):
            try:
                await _call(client, "POST", f"{phone_number_id}/smb_app_data", token,
                            json={"messaging_product": "whatsapp", "sync_type": sync})
                out[sync] = "asked"
            except Exception as e:
                out[sync] = f"failed: {str(e)[:160]}"
    return out


# ── Has the phone shared its contacts? ───────────────────────────────────────

SYNCS = ("smb_app_state_sync", "history")
_WAIT = 24 * 3600          # Meta sends the contacts within minutes; a day of nothing means it won't


async def contacts_state(db, account: dict) -> dict:
    """{"state", "known", "asked_at", "problem"} for a number kept in the WhatsApp Business app.
    shared: Uri knows people from the phone. waiting: asked, nothing yet. missing: never asked (numbers
    connected before 11 Dec 2026), Meta refused, or nothing came - the owner must reconnect once."""
    from .labels import PEOPLE
    sync = account.get("phone_sync") or {}
    known = await db[PEOPLE].count_documents({"workspace_id": account.get("workspace_id"),
                                              "$or": [{"saved": True}, {"chatted": True}]})
    failed = [str(sync.get(k))[len("failed: "):] for k in SYNCS if str(sync.get(k) or "").startswith("failed")]
    asked_at = sync.get("at")
    if known:
        state = "shared"
    elif sync.get("asked") and not failed and asked_at and (now() - _aware(asked_at)).total_seconds() < _WAIT:
        state = "waiting"
    else:
        state = "missing"
    return {"state": state, "known": known, "asked_at": asked_at, "problem": failed[0] if failed else ""}

