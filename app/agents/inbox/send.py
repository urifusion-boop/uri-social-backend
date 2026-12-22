"""
Unified Inbox — replying (PRD §8.4).

Sending is the half that can hurt a customer. Ingestion getting something wrong shows
an agent a bad row; sending getting something wrong messages a real person, twice, or
at a moment the platform forbids. Four rules, each the opposite of the shortcut:

· **Record the intent BEFORE calling the provider.** A send that times out may well
  have arrived. If the outbox row is written after the call, that message is invisible
  and the natural fix — retry — messages the customer again.

· **A timeout is UNKNOWN, never FAILED.** FAILED invites a retry. UNKNOWN says a human
  must look, which is the honest state when the provider never answered.

· **Idempotency is keyed by the caller.** A double-clicked send button and a retried
  HTTP request are indistinguishable from here, so the client supplies a key and the
  second call returns the first result instead of sending again.

· **Eligibility is checked against a recorded window, not a guess.** Outside Meta's
  24-hour window a free-form reply is refused up front, with a reason the composer can
  show, rather than sent and rejected by the provider in front of the customer.
"""
from __future__ import annotations

from datetime import timezone
from typing import Any, Awaitable, Callable, Optional

from bson import ObjectId

from . import labels
from .entities import (
    AUDIT, CONVERSATIONS, MESSAGES, OUTBOX, Delivery, Direction, Kind, now,
)


class SendRefused(Exception):
    """Refused before the provider was called. Carries a reason the UI can show."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail or reason


class ProviderTimeout(Exception):
    """The provider never answered. The message may or may not have been delivered."""


# A transport is injected so the decision logic here is testable without Meta, and so
# each platform's quirks stay behind one boundary.
Transport = Callable[[dict, dict, str], Awaitable[str]]


def reply_window_open(conv: dict, at=None) -> bool:
    """Meta allows a free-form reply for 24 hours after the customer's last message.

    An unset expiry means NOT KNOWN, and not-known refuses. Treating it as open is how
    you send into a closed window and get an error in front of the customer.
    """
    expires = conv.get("reply_window_expires_at")
    if not expires:
        return False
    # Mongo hands back NAIVE datetimes while now() is timezone-aware, and comparing
    # the two raises rather than returning False — so the composer 500s instead of
    # refusing. Stored times are UTC, so that is what a naive one is read as.
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return expires > (at or now())


def check_eligibility(conv: dict, at=None) -> None:
    """Raise SendRefused if this conversation cannot be replied to right now."""
    if conv.get("kind") == Kind.COMMENT.value:
        return                      # public comment threads have no 24-hour window

    if not reply_window_open(conv, at):
        raise SendRefused(
            "window_closed",
            "The 24-hour reply window has closed. Meta only allows a free-form reply "
            "within 24 hours of the customer's last message.",
        )


async def _existing_by_key(db, workspace_id: str, key: str) -> Optional[dict]:
    if not key:
        return None
    return await db[OUTBOX].find_one({"workspace_id": workspace_id, "idempotency_key": key})


async def send_reply(
    db,
    workspace_id: str,
    conversation_id: str,
    text: str,
    idempotency_key: str,
    actor_id: str,
    transport: Transport,
    account: Optional[dict] = None,
    template: bool = False,
    reply_to: str = "",
    order_update: bool = False,
    pictures: Optional[list[dict]] = None,
    picture_transport: Optional[Callable[..., Awaitable[str]]] = None,
    extras: Optional[dict] = None,
) -> dict:
    """Send one reply. Returns the outbox record. `template`: a pre-approved WhatsApp
    template, the one kind of message allowed outside the 24-hour window.
    `pictures`: catalog photos ({item_id, name, url, caption}, pictures.resolve) sent right after the
    text, or on their own when there is no text. Private chats only.
    `extras`: something to tap with the message (rich.py), given to the transport.

    Never raises for a provider failure — a failure is a recorded state, because the
    agent needs to see what happened to their message, not an exception.
    """
    text = (text or "").strip()
    pictures = [p for p in (pictures or []) if isinstance(p, dict) and p.get("url")]
    if not text and not pictures:
        raise SendRefused("empty", "A reply cannot be empty.")

    # Idempotency first: before any lookup, so a retry is cheap and, more importantly,
    # cannot take a different path than the original.
    prior = await _existing_by_key(db, workspace_id, idempotency_key)
    if prior:
        return prior

    if not ObjectId.is_valid(conversation_id):
        raise SendRefused("not_found", "No such conversation.")

    conv = await db[CONVERSATIONS].find_one(
        {"_id": ObjectId(conversation_id), "workspace_id": workspace_id})
    if not conv:
        # Scoped by workspace, so another tenant's id is indistinguishable from a
        # wrong one. That is the point.
        raise SendRefused("not_found", "No such conversation.")

    # Every automatic message goes through here, so a label that keeps Jane out (labels.py) holds
    # whatever tried to send: a reply, a holding line, a rule, a welcome or an away message.
    if actor_id == labels.AGENT_ACTOR:
        why = await labels.quiet(db, workspace_id, conv)
        if labels.blocks(why, order_update):
            raise SendRefused("jane_off", f"Jane is off here: {why['text']}")

    if not template:
        check_eligibility(conv)

    from . import pictures as photos
    if pictures and (template or not photos.can_send_pictures(conv)):
        if not text:
            raise SendRefused("no_pictures_here", "Photos can only be sent in a private chat.")
        pictures = []

    # A comment reply goes to the specific comment, not the post. Resolved here so the
    # transport stays a thin provider call with no queries of its own.
    if conv.get("kind") == Kind.COMMENT.value and reply_to:
        conv = {**conv, "_reply_to": reply_to}
    elif conv.get("kind") == Kind.COMMENT.value:
        latest = await db[MESSAGES].find(
            {"workspace_id": workspace_id, "conversation_id": conversation_id,
             "direction": Direction.INBOUND.value},
        ).sort("received_at", -1).limit(1).to_list(1)
        if not latest:
            raise SendRefused("no_target", "Nothing to reply to in this thread yet.")
        conv = {**conv, "_reply_to": latest[0].get("provider_message_id", "")}

    outbox = {
        "workspace_id": workspace_id,
        "conversation_id": conversation_id,
        "idempotency_key": idempotency_key,
        "actor_id": actor_id,
        "text": text,
        **({"pictures": [{"item_id": p.get("item_id", ""), "name": p.get("name", "")} for p in pictures]}
           if pictures else {}),
        "delivery": Delivery.PENDING.value,
        "provider_message_id": "",
        "failure_reason": "",
        "created_at": now(),
    }
    res = await db[OUTBOX].insert_one(dict(outbox))
    outbox_id = res.inserted_id

    async def _finish(delivery: str, provider_message_id: str = "", failure: str = ""):
        await db[OUTBOX].update_one(
            {"_id": outbox_id},
            {"$set": {"delivery": delivery,
                      "provider_message_id": provider_message_id,
                      "failure_reason": failure,
                      "completed_at": now()}},
        )
        await db[AUDIT].insert_one({
            "workspace_id": workspace_id, "actor_id": actor_id,
            "action": "inbox.reply", "conversation_id": conversation_id,
            "delivery": delivery, "at": now(),
        })
        return {**outbox, "_id": outbox_id, "delivery": delivery,
                "provider_message_id": provider_message_id, "failure_reason": failure}

    if extras:
        conv = {**conv, "_extras": extras}
    sent_pictures: list[dict] = []

    async def _send_pictures() -> None:
        try:
            from app.agents.checkout import chat_buttons
            buttons = await chat_buttons.for_pictures(db, conv, pictures)
        except Exception as e:                      # a photo never waits on its buttons
            print(f"[Inbox] no buy buttons in {conversation_id}: {type(e).__name__}: {e}", flush=True)
            buttons = {}
        under = conv.get("platform") == "whatsapp"      # elsewhere the buttons come after the photos
        for i, pic in enumerate(pictures):
            row = {"item_id": pic.get("item_id", ""), "name": pic.get("name", ""), "delivery": Delivery.FAILED.value,
                   "failure_reason": ""}
            try:
                link = await photos.sendable_url(db, pic["url"])
                pid = await (picture_transport or photos.send_picture)(
                    conv, account or {}, link, pic.get("caption", ""), **({"buttons": buttons[i]} if under and i in buttons else {}))
                if not pid:
                    raise Exception("provider returned no message id")
                await db[MESSAGES].insert_one({
                    "workspace_id": workspace_id, "conversation_id": conversation_id, "provider_message_id": pid,
                    "direction": Direction.OUTBOUND.value, "text": pic.get("caption", ""),
                    "attachments": [{"type": "image", "url": link, "mime_type": "image/jpeg", "status": "stored",
                                     "filename": pic.get("name", ""), "catalog_item_id": pic.get("item_id", ""),
                                     **({"team_photo": True} if pic.get("upload_id") else {})}],
                    "parent_id": "", "provider_timestamp": now(), "received_at": now(),
                    "delivery": Delivery.ACCEPTED.value, "actor_id": actor_id,
                })
                row.update(delivery=Delivery.ACCEPTED.value, provider_message_id=pid)
            except ProviderTimeout as e:
                row.update(delivery=Delivery.UNKNOWN.value, failure_reason=str(e) or "provider timeout")
            except Exception as e:
                row["failure_reason"] = str(e)[:300]
                print(f"[Inbox] photo of {pic.get('name')!r} not sent in {conversation_id}: {row['failure_reason']}",
                      flush=True)
            sent_pictures.append(row)
        if any(r["item_id"] and r["delivery"] == Delivery.ACCEPTED.value for r in sent_pictures):
            await db[CONVERSATIONS].update_one({"_id": conv["_id"]}, {"$set": {"item_shown_at": now()}})     # for Insights
        shown = [i for i in buttons if sent_pictures[i]["delivery"] == Delivery.ACCEPTED.value]
        if shown and not under:
            await _offer_to_buy([pictures[i] for i in shown], [buttons[i] for i in shown])

    async def _offer_to_buy(items: list[dict], ids: list) -> None:
        """Instagram and Messenger: one line after the photos, with the buttons on it."""
        one = len(items) == 1
        line = items[0].get("caption") or items[0]["name"] if one else "Tap the one you'd like to buy, or tell me which."
        replies = ids[0] if one else [(b[0][0], p["name"]) for p, b in zip(items, ids)]
        try:
            pid = await transport({**conv, "_extras": {"replies": replies}}, account or {}, line)
        except Exception as e:                      # the photos are there; they can still type
            print(f"[Inbox] buy buttons not sent in {conversation_id}: {type(e).__name__}: {str(e)[:160]}", flush=True)
            return
        if pid:
            await db[MESSAGES].insert_one({
                "workspace_id": workspace_id, "conversation_id": conversation_id, "provider_message_id": pid,
                "direction": Direction.OUTBOUND.value, "text": line, "attachments": [], "parent_id": "", "provider_timestamp": now(),
                "received_at": now(), "delivery": Delivery.ACCEPTED.value, "actor_id": actor_id})

    if not text:
        # Photos on their own: the first one that arrives stands for the reply.
        await _send_pictures()
        first = next((r for r in sent_pictures if r["delivery"] == Delivery.ACCEPTED.value), None)
        if not first:
            done = await _finish(Delivery.FAILED.value, failure=sent_pictures[0]["failure_reason"] if sent_pictures else "")
            return {**done, "pictures": sent_pictures}
        await db[CONVERSATIONS].update_one({"_id": conv["_id"]}, {"$set": {"last_activity_at": now()}})
        from .agent import AGENT_ACTOR
        if actor_id != AGENT_ACTOR:
            from . import onebox
            await onebox.record_outbound(db, workspace_id, conv, first["provider_message_id"], actor_id)
        done = await _finish(Delivery.ACCEPTED.value, first["provider_message_id"])
        return {**done, "pictures": sent_pictures}

    try:
        provider_message_id = await transport(conv, account or {}, text)
    except ProviderTimeout as e:
        # NOT failed. It may have arrived; a retry could double-send.
        return await _finish(Delivery.UNKNOWN.value, failure=str(e) or "provider timeout")
    except Exception as e:
        return await _finish(Delivery.FAILED.value, failure=str(e)[:500])

    if not provider_message_id:
        # The provider answered without an id, so there is nothing to reconcile against
        # later. Not a success.
        return await _finish(Delivery.UNKNOWN.value,
                             failure="provider returned no message id")

    await db[MESSAGES].insert_one({
        "workspace_id": workspace_id,
        "conversation_id": conversation_id,
        "provider_message_id": provider_message_id,
        "direction": Direction.OUTBOUND.value,
        "text": text,
        "attachments": [],
        "parent_id": "",
        "provider_timestamp": now(),
        "received_at": now(),
        "delivery": Delivery.ACCEPTED.value,
        "actor_id": actor_id,
    })
    await db[CONVERSATIONS].update_one(
        {"_id": conv["_id"]}, {"$set": {"last_activity_at": now()}})

    # A person's reply counts toward the conversation's message cap, and marks it
    # human-handled (the cap limits the AI's cost, never a person's conversation). The
    # agent's own substantive replies are counted by the Onebox reservation instead.
    from .agent import AGENT_ACTOR
    if actor_id != AGENT_ACTOR:
        from . import onebox
        await onebox.record_outbound(db, workspace_id, conv, provider_message_id, actor_id)
    if pictures:        # after the words they belong to; a photo that fails never un-sends the reply
        await _send_pictures()
    done = await _finish(Delivery.ACCEPTED.value, provider_message_id)
    return {**done, "pictures": sent_pictures} if pictures else done
