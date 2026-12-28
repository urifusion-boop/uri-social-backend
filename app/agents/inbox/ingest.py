"""
Unified Inbox — taking events from Meta and turning them into conversations.

The security boundary of the whole feature. This endpoint has no JWT: Meta calls it
directly, so the signature is the ONLY thing distinguishing a real event from anyone
who guessed the URL. Without it, a stranger could POST a fabricated customer message
into a business's inbox and an agent would answer it (PRD §8.3).

Three rules, each learned from how these go wrong:

· **Verify against the RAW body.** Re-serialising JSON changes bytes — key order,
  spacing, unicode escapes — and the HMAC then never matches. The raw bytes are what
  Meta signed.

· **Acknowledge fast, process after.** Meta retries anything slow or non-200, which
  turns one event into several. The raw event is stored and a 200 returned before any
  normalisation work.

· **Deduplicate on the provider's own id.** At-least-once delivery is the contract, so
  the same message WILL arrive twice. A unique index on (account, provider_message_id)
  makes the second arrival a no-op rather than a duplicate in the agent's list.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from bson import ObjectId
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from .entities import (
    AUDIT, CONVERSATIONS, IDENTITIES, MESSAGES, RAW_EVENTS,
    Conversation, ContactIdentity, Delivery, Direction, Kind, Message, Platform, now,
)


class SignatureError(Exception):
    """The request did not come from Meta, or was tampered with in flight."""


def ad_text(*parts) -> str:
    """The ad's own words from a referral (headline, body or title), tidied and capped. Shown to
    Jane as what the ad said; never used to decide that a chat came from an ad."""
    return " | ".join(" ".join(str(p).split()) for p in parts if p and str(p).strip())[:500]


def verify_signature(raw_body: bytes, header: str, app_secret: str) -> bool:
    """Meta's X-Hub-Signature-256 over the raw request body.

    compare_digest, not ==: a plain comparison leaks how much of the signature matched
    through its timing, which is enough to forge one given enough attempts.
    """
    if not header or not app_secret:
        return False
    prefix, _, sent = header.partition("=")
    if prefix != "sha256" or not sent:
        return False
    expected = hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sent)


async def ensure_indexes(db) -> None:
    """The uniqueness that makes redelivery harmless.

    Enforced by the DATABASE, not by a check-then-insert in application code: two
    workers processing the same retry would both find nothing and both insert.
    """
    await db[MESSAGES].create_index(
        [("workspace_id", 1), ("provider_message_id", 1)], unique=True, name="uniq_provider_message")
    await db[IDENTITIES].create_index(
        [("workspace_id", 1), ("platform", 1), ("external_user_id", 1)],
        unique=True, name="uniq_identity")
    await db[CONVERSATIONS].create_index(
        [("workspace_id", 1), ("platform", 1), ("kind", 1), ("external_thread_id", 1)],
        unique=True, name="uniq_thread")
    await db[CONVERSATIONS].create_index([("workspace_id", 1), ("last_activity_at", -1)])
    await db[RAW_EVENTS].create_index([("received_at", -1)])
    from . import labels, onebox
    await labels.create_indexes(db)
    await db[onebox.EVENTS].create_index([("workspace_id", 1), ("event_id", 1)], unique=True, name="uniq_onebox_event")
    await db[onebox.LEDGER].create_index(
        [("workspace_id", 1), ("period_id", 1), ("billing_conversation_id", 1)], unique=True, name="uniq_usage_ledger")
    await db[onebox.SUBSCRIPTIONS].create_index([("workspace_id", 1)], unique=True, name="uniq_onebox_subscription")
    await db[onebox.BILLING_CONVERSATIONS].create_index([("workspace_id", 1), ("conversation_id", 1), ("started_at", -1)])


async def store_raw(db, platform: str, raw_body: bytes, headers: dict) -> str:
    """Persist what arrived, before interpreting any of it.

    Kept so a normalisation bug can be replayed rather than losing the customer's
    message, and so reconciliation has something to compare against (PRD §8.3).
    """
    doc = {
        "platform": platform,
        "body": raw_body.decode("utf-8", errors="replace"),
        "body_sha256": hashlib.sha256(raw_body).hexdigest(),
        "headers": {k: v for k, v in headers.items() if k.lower().startswith("x-hub")},
        "received_at": now(),
        "processed": False,
    }
    res = await db[RAW_EVENTS].insert_one(doc)
    return str(res.inserted_id)


def _ts(value: Any) -> Optional[datetime]:
    """Meta sends epoch seconds in some payloads and milliseconds in others."""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    if n > 1e11:          # milliseconds
        n /= 1000
    return datetime.fromtimestamp(n, timezone.utc)


def describe_unparsed(payload: dict) -> str:
    """Why a delivery yielded no events, in one line, without the message text.

    A webhook that parses to nothing is indistinguishable from one Meta never
    sent, which is the difference between "our parser dropped it" and "the Page
    is not subscribed" — hours of looking in the wrong place. Says what the
    payload actually contained instead: the shapes below are the ones that
    legitimately carry no new customer message, and `standby` means another app
    is the primary receiver for that Page, so this app gets a copy it may not
    reply to (Meta's handover protocol).
    """
    notes: list[str] = []
    for entry in payload.get("entry") or []:
        shapes = sorted(k for k in entry.keys() if k != "id" and k != "time")
        for m in entry.get("messaging") or []:
            kinds = sorted(k for k in m.keys() if k not in ("sender", "recipient", "timestamp"))
            if (m.get("message") or {}).get("is_echo"):
                kinds.append("is_echo")
            notes.append(f"messaging[{','.join(kinds) or 'empty'}]")
        for ch in entry.get("changes") or []:
            notes.append(f"change[field={ch.get('field')!r},"
                         f"item={(ch.get('value') or {}).get('item')!r}]")
        if not notes:
            notes.append(f"entry keys {shapes}")
    return "; ".join(notes) or "no entries"


def parse_meta_event(payload: dict) -> list[dict]:
    """Flatten a Meta webhook into normalised events.

    One POST can carry several entries, each with several changes, across pages — so
    this returns a list. Anything unrecognised is skipped rather than guessed at: a
    half-understood event in an agent's inbox is worse than a gap the health check
    reports.
    """
    if payload.get("object") == "whatsapp_business_account":
        from .whatsapp import parse
        return parse(payload)
    events: list[dict] = []
    for entry in payload.get("entry") or []:
        account_id = str(entry.get("id") or "")

        # Messenger / Instagram DMs
        for m in entry.get("messaging") or []:
            msg = m.get("message") or {}
            if not msg or msg.get("is_echo"):
                continue      # echoes are our own sends coming back
            from .rich import tapped
            # A click-to-message ad says which ad opened the thread. Provider-supplied
            # only; never guessed from the wording.
            ref = msg.get("referral") or m.get("referral") or {}
            ad_id = str(ref.get("ad_id") or "") if (ref.get("source") or "").upper() in ("ADS", "") else ""
            events.append({
                "source_ad_id": ad_id,
                # What the ad said, when Meta includes it, so Jane can pick up where the ad left off.
                "source_ad_text": ad_text((ref.get("ads_context_data") or {}).get("ad_title")) if ad_id else "",
                "type": "dm",
                "external_account_id": account_id,
                "external_user_id": str((m.get("sender") or {}).get("id") or ""),
                "external_thread_id": str((m.get("sender") or {}).get("id") or ""),
                "provider_message_id": str(msg.get("mid") or ""),
                "text": msg.get("text") or "",
                "button": tapped((msg.get("quick_reply") or {}).get("payload")),
                "attachments": msg.get("attachments") or [],
                "provider_timestamp": _ts(m.get("timestamp")),
            })

        # Comments on owned posts and ads
        for ch in entry.get("changes") or []:
            v = ch.get("value") or {}
            if ch.get("field") not in ("comments", "feed"):
                continue
            if v.get("item") not in (None, "comment"):
                continue
            comment_id = str(v.get("comment_id") or v.get("id") or "")
            if not comment_id:
                continue
            frm = v.get("from") or {}
            # Instagram and Facebook disagree on shape: FB sends post_id and from.name,
            # Instagram sends media as an OBJECT and from.username. Reading them the
            # same way yields "{'id': ...}" as a thread id and a blank commenter name.
            media = v.get("media")
            media_id = media.get("id") if isinstance(media, dict) else media
            events.append({
                "type": "comment",
                "external_account_id": account_id,
                "external_user_id": str(frm.get("id") or ""),
                "display_name": frm.get("name") or frm.get("username") or "",
                # The post is the thread: every comment on it belongs together.
                "external_thread_id": str(v.get("post_id") or media_id or comment_id),
                "provider_message_id": comment_id,
                "parent_id": str((v.get("parent_id") or "")),
                "text": v.get("message") or v.get("text") or "",
                "provider_timestamp": _ts(v.get("created_time")),
                # Provider-supplied only. Never derived from the comment's wording.
                "source_post_id": str(v.get("post_id") or media_id or ""),
                "source_ad_id": str(v.get("ad_id") or ""),
            })
    return events


async def _upsert_identity(db, workspace_id: str, platform: str, ev: dict) -> str:
    """The person, on this platform only.

    Never looks for a matching person on another platform: two identities that happen
    to share a display name are not evidence of the same human, and a wrong merge shows
    one customer another customer's conversation.
    """
    key = {"workspace_id": workspace_id, "platform": platform,
           "external_user_id": ev.get("external_user_id") or ""}
    update: dict[str, Any] = {"$setOnInsert": {**key, "first_seen_at": now()}}
    # Only when there is something to set: Mongo rejects an empty $set outright, and
    # DM webhooks carry no display name at all, so this is the common path.
    if ev.get("display_name"):
        update["$set"] = {"display_name": ev["display_name"]}

    doc = await db[IDENTITIES].find_one_and_update(
        key, update, upsert=True, return_document=True,
    )
    return str(doc["_id"])


async def _upsert_conversation(db, workspace_id: str, channel_account_id: str,
                               platform: str, ev: dict, identity_id: str) -> str:
    kind = Kind.COMMENT.value if ev["type"] == "comment" else Kind.DM.value
    key = {"workspace_id": workspace_id, "platform": platform, "kind": kind,
           "external_thread_id": ev.get("external_thread_id") or ""}
    on_insert = {
        **key, "contact_identity_id": identity_id, "status": "open",
        "assignee_id": "", "tags": [],
    }
    # Attribution is written ONCE, on insert, and only from what the provider sent.
    for field in ("source_post_id", "source_ad_id"):
        if ev.get(field):
            on_insert[field] = ev[field]
            on_insert["attribution_evidence"] = "referral" if ev["type"] == "dm" else "provider_webhook"
    if ev.get("source_ad_id") and ev.get("source_ad_text"):
        on_insert["source_ad_text"] = ev["source_ad_text"]
    on_insert["created_at"] = now()

    set_fields: dict[str, Any] = {
        "last_activity_at": ev.get("provider_timestamp") or now(),
        # Every message moves the thread to the account that received it. Disconnecting deletes
        # the account's record and reconnecting makes a new one, so a thread left on the record
        # it began with could receive messages but not be answered.
        "channel_account_id": channel_account_id,
    }
    if ev.get("external_account_id"):
        set_fields["channel_external_id"] = str(ev["external_account_id"])
    # An inbound DM reopens the provider's 24-hour free-form reply window. Recorded
    # from the message's OWN timestamp, not arrival: a webhook retried an hour late
    # would otherwise buy an hour of window that does not exist.
    if kind == Kind.DM.value:
        base = ev.get("provider_timestamp") or now()
        set_fields["reply_window_expires_at"] = base + timedelta(hours=24)

    if not await db[CONVERSATIONS].find_one(key, {"_id": 1}):
        from .labels import starting_labels
        on_insert["tags"] = await starting_labels(db, workspace_id, platform, key["external_thread_id"],
                                                  bool(ev.get("source_ad_id")))
    doc = await db[CONVERSATIONS].find_one_and_update(
        key,
        {"$setOnInsert": on_insert,
         # New activity on a resolved thread REOPENS it (PRD §4.2) — a customer writing
         # again is unambiguously work, whatever an agent concluded earlier.
         "$set": set_fields},
        upsert=True, return_document=True,
    )
    if doc.get("status") == "resolved":
        await db[CONVERSATIONS].update_one({"_id": doc["_id"]}, {"$set": {"status": "open", "queue": ""}})
    # A thread that already existed and is now reopened from an ad: the ad gets the
    # credit for this lead, but only if nothing claimed it first.
    if ev.get("source_ad_id") and not doc.get("source_ad_id"):
        await db[CONVERSATIONS].update_one(
            {"_id": doc["_id"], "source_ad_id": {"$in": ["", None]}},
            {"$set": {"source_ad_id": ev["source_ad_id"], "attribution_evidence": "referral",
                      "source_ad_text": ev.get("source_ad_text") or ""},
             "$addToSet": {"tags": "Ad lead"}})
    return str(doc["_id"])


async def record_event(db, workspace_id: str, channel_account_id: str,
                       platform: str, ev: dict) -> Optional[str]:
    """Store one normalised event. Returns the message id, or None if already seen.

    Idempotent by the provider's own message id: Meta's delivery guarantee is
    at-least-once, so this WILL be called twice for the same message and the second
    call must change nothing.
    """
    if not ev.get("provider_message_id"):
        return None      # nothing to deduplicate on; safer to drop than to duplicate

    existing = await db[MESSAGES].find_one(
        {"workspace_id": workspace_id, "provider_message_id": ev["provider_message_id"]},
        {"_id": 1},
    )
    if existing:
        return None

    # An edit or a deletion changes the message it refers to; no new message, nothing for Jane.
    changes = ev.get("edit_of") or ev.get("revoke_of")
    if changes:
        original = await db[MESSAGES].find_one(
            {"workspace_id": workspace_id, "provider_message_id": changes}, {"text": 1, "original_text": 1})
        if original:
            update = {"edited_at": now()}
            if ev.get("edit_of") and ev.get("text"):
                update.update(text=ev["text"], edited=True)
            elif ev.get("revoke_of"):
                update.update(text="[Message deleted]", deleted=True)
            if "original_text" not in original:
                update["original_text"] = original.get("text", "")
            await db[MESSAGES].update_one({"_id": original["_id"]}, {"$set": update})
            return None
        if ev.get("revoke_of") or not ev.get("text"):
            return None             # a change to a message Uri never had: nothing to show

    identity_id = await _upsert_identity(db, workspace_id, platform, ev)
    conversation_id = await _upsert_conversation(
        db, workspace_id, channel_account_id, platform, ev, identity_id)

    msg = {
        "workspace_id": workspace_id,
        "conversation_id": conversation_id,
        # A comment thread is the post, so the conversation only knows its first commenter.
        "contact_identity_id": identity_id,
        "provider_message_id": ev["provider_message_id"],
        "direction": Direction.INBOUND.value,
        "text": ev.get("text") or "",
        "attachments": ev.get("attachments") or [],
        "parent_id": ev.get("parent_id") or "",
        "provider_timestamp": ev.get("provider_timestamp"),
        "received_at": now(),
        "delivery": Delivery.ACCEPTED.value,
        **({"no_reply": ev["no_reply"]} if ev.get("no_reply") else {}),
        **({"button": ev["button"]} if ev.get("button") else {}),
    }
    try:
        res = await db[MESSAGES].insert_one(msg)
    except Exception as e:
        # The unique index firing IS the dedup working — a concurrent retry got here
        # first. Not an error worth surfacing.
        if "duplicate" in str(e).lower() or "E11000" in str(e):
            return None
        raise
    # Counted toward its billing conversation (never raises: a billing hiccup must not
    # cost a customer message).
    from . import onebox
    conv = await db[CONVERSATIONS].find_one({"_id": ObjectId(conversation_id)})
    if conv:
        await onebox.record_inbound(db, workspace_id, conv, ev["provider_message_id"],
                                    ev.get("provider_timestamp"))
    return str(res.inserted_id)
