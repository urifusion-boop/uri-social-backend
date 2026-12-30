"""
Unified Inbox — the webhook Meta calls, and the endpoints the inbox screen reads.

The webhook has no JWT: Meta calls it directly, so the signature is the only thing
separating a real customer message from anything a stranger POSTs at the URL.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import re
from typing import Optional

from bson import ObjectId

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel

from app.core.config import settings
from app.dependencies import get_active_brand_context, get_db_dependency

from .entities import CHANNEL_ACCOUNTS, CONVERSATIONS, IDENTITIES, MESSAGES, OUTBOX, now
from .channels import (
    SOCIAL_CONNECTIONS, _workspace_of, account_for_event, fetch_contact_name,
    begin_replace, finish_replace, in_sync_with_connections, link_workspace_channels,
    release_channels, subscription_issue,
)
from . import agent, instructions, labels, phone_app, rules, team_topics
from .forward import FORWARD_HEADER, claimed_by_staging, forward_delivery, forward_url, handled_remotely
from .meta_transport import meta_transport
from .send import SendRefused, send_reply
from .ingest import (
    describe_unparsed, ensure_indexes, parse_meta_event, record_event, store_raw,
    verify_signature,
)

router = APIRouter(prefix="/inbox", tags=["Unified Inbox"])


@router.get("/webhooks/meta")
async def verify_meta_webhook(
    hub_mode: str = Query("", alias="hub.mode"),
    hub_challenge: str = Query("", alias="hub.challenge"),
    hub_verify_token: str = Query("", alias="hub.verify_token"),
) -> Response:
    """Meta's subscription handshake — it GETs this once and expects the challenge back.

    Returns the challenge as PLAIN TEXT. Meta compares the body byte for byte, so a
    JSON-wrapped or quoted response fails the handshake with no useful error.
    """
    expected = getattr(settings, "META_WEBHOOK_VERIFY_TOKEN", "") or ""
    if hub_mode == "subscribe" and expected and hub_verify_token == expected:
        return Response(content=hub_challenge, media_type="text/plain")
    raise HTTPException(status_code=403, detail="verification failed")


async def _claimed_here(db, raw_body: bytes) -> bool:
    try:
        payload = json.loads(raw_body)
        events = parse_meta_event(payload) + [{"external_account_id": n} for _, n, _ in phone_app.changes(payload)]
    except ValueError:
        return False
    return await claimed_by_staging(events, lambda account_id: account_for_event(db, account_id))


@router.post("/webhooks/meta")
async def receive_meta_webhook(
    request: Request,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
) -> dict:
    """Instagram, Messenger and WhatsApp events land here.

    Acknowledge quickly and process after: Meta retries anything slow or non-200, and
    a retry storm turns one customer message into several. The raw event is stored
    first so a normalisation bug can be replayed rather than losing the message.
    """
    raw_body = await request.body()
    signature = request.headers.get("x-hub-signature-256", "")
    if not verify_signature(raw_body, signature, settings.META_APP_SECRET):
        print("[Inbox] rejected a webhook with a missing/invalid signature", flush=True)
        raise HTTPException(status_code=401, detail="invalid signature")

    if not request.headers.get(FORWARD_HEADER):
        target = forward_url(await _claimed_here(db, raw_body))
        remote = await forward_delivery(target, raw_body, signature) if target else None
        if handled_remotely(remote):
            print(f"[Inbox] webhook handled by the forward target: {remote}", flush=True)
            return {"status": "forwarded", "events": remote.get("events", 0), "stored": 0, "matched": 0}

    try:
        payload = json.loads(raw_body)
    except ValueError:
        payload = None
    # Past chats from the owner's phone are private: who they talked to is used, what was said is
    # never kept, not even in the raw log.
    if not (isinstance(payload, dict) and phone_app.is_history(payload)):
        await store_raw(db, "meta", raw_body, dict(request.headers))
    if not isinstance(payload, dict):
        return {"status": "ignored", "reason": "unparseable body"}

    events = parse_meta_event(payload)
    if payload.get("object") == "whatsapp_business_account":
        from .whatsapp import apply_statuses
        await apply_statuses(db, payload)
        from_phone = await phone_app.apply(db, payload, account_for_event)
        if from_phone and not events:
            return {"status": "ok", "events": from_phone, "stored": from_phone, "matched": from_phone}
    # Logged on EVERY delivery, including ones that parse to nothing: silence in
    # the log then means Meta sent nothing, rather than us dropping it quietly.
    print(f"[Inbox] webhook received: object={payload.get('object')!r} "
          f"entries={len(payload.get('entry') or [])} parsed={len(events)}", flush=True)
    # A delivery that parses to nothing is the hardest case to diagnose from the
    # outside — it looks identical to Meta never sending it. Say what was in it.
    if not events:
        print(f"[Inbox] nothing to store from that delivery: "
              f"{describe_unparsed(payload)}", flush=True)
    stored = 0
    matched = 0
    for ev in events:
        account = await account_for_event(db, ev.get("external_account_id"))
        if account:
            matched += 1
        if not account:
            # An event for an account nobody connected. Dropping it is right: there is
            # no workspace to file it under, and guessing one would put a stranger's
            # message in somebody's inbox.
            print(f"[Inbox] event for unconnected account {ev.get('external_account_id')}", flush=True)
            continue
        # The DM payload has no name, only a scoped id. Fetched once, when the
        # identity is new, so a busy thread is not a request per message.
        if not ev.get("display_name") and ev.get("external_user_id"):
            known = await db[IDENTITIES].find_one(
                {"workspace_id": account["workspace_id"],
                 "external_user_id": ev["external_user_id"]},
                {"display_name": 1},
            )
            if known and known.get("display_name"):
                ev["display_name"] = known["display_name"]
            else:
                ev["display_name"] = await fetch_contact_name(
                    ev["external_user_id"], account.get("access_token", ""))

        msg_id = await record_event(
            db, account["workspace_id"], str(account["_id"]),
            account.get("platform") or "facebook", ev)
        if msg_id:
            stored += 1
            # After the message is safely stored, never before: a model outage must
            # not cost a customer message (PRD §8.7).
            stored_msg = await db[MESSAGES].find_one(
                {"_id": ObjectId(msg_id)}, {"conversation_id": 1})
            if stored_msg:
                agent.schedule(_files_then_agent(db, account, stored_msg["conversation_id"], msg_id))
    print(f"[Inbox] webhook stored {stored}/{len(events)} event(s)", flush=True)
    return {"status": "ok", "events": len(events), "stored": stored, "matched": matched}


@router.get("/media/{message_id}/{index}")
async def inbox_media(
    message_id: str,
    index: int,
    request: Request,
    exp: int = 0,
    sig: str = "",
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """A customer's photo or file. An <img> or <video> can't send the login token, so the
    link itself carries an expiring signature, issued only to people who can open the thread."""
    from fastapi.responses import StreamingResponse
    from . import media
    if not (ObjectId.is_valid(message_id) and media.link_ok(message_id, index, exp, sig)):
        raise HTTPException(status_code=404, detail="This file link has expired. Reopen the conversation.")
    msg = await db[MESSAGES].find_one({"_id": ObjectId(message_id)}, {"attachments": 1})
    atts = (msg or {}).get("attachments") or []
    if not (0 <= index < len(atts)) or not (atts[index] or {}).get("key"):
        raise HTTPException(status_code=404, detail="File not found.")
    att = atts[index]
    byte_range = request.headers.get("range", "")
    if byte_range and not re.fullmatch(r"bytes=\d*-\d*", byte_range):
        byte_range = ""
    try:
        obj = await asyncio.get_event_loop().run_in_executor(None, media.open_file, att, byte_range)
    except Exception as e:
        print(f"[InboxMedia] couldn't open {message_id}/{index}: {e}", flush=True)
        raise HTTPException(status_code=404, detail="File not found.")
    headers = media.serve_headers(att)
    headers["Content-Length"] = str(obj.get("ContentLength") or 0)
    status = 200
    if byte_range and obj.get("ContentRange"):
        headers["Content-Range"] = obj["ContentRange"]
        status = 206
    body = obj["Body"]
    return StreamingResponse(body.iter_chunks(64 * 1024), status_code=status, headers=headers,
                             media_type=headers["Content-Type"])


def _is_recent(at) -> bool:
    """Within the couple of minutes a file takes to be fetched after its message arrives."""
    if not isinstance(at, datetime):
        return False
    at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - at < timedelta(minutes=3)


async def _files_then_agent(db, account: dict, conversation_id: str, msg_id: str) -> None:
    """Keep the customer's photos and files before Meta's links expire, and describe the
    photos, so Jane sees them when she reads the message."""
    from . import media
    try:
        await media.store_attachments(db, account, msg_id)
    except Exception as e:  # a file problem must never cost the reply
        print(f"[InboxMedia] attachments on {msg_id} skipped: {e}", flush=True)
    await agent.process_inbound(db, account["workspace_id"], conversation_id, msg_id)


@router.get("/conversations")
async def list_conversations(
    channel: Optional[str] = None,
    status: Optional[str] = None,
    assignee: Optional[str] = None,
    limit: int = 50,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """The inbox list. Scoped to the caller's workspace, always."""
    q: dict = {"workspace_id": brand_ctx.get("brand_id")}
    if channel:
        q["platform"] = channel
    if status:
        q["status"] = status
    if assignee:
        q["assignee_id"] = assignee

    rows = await db[CONVERSATIONS].find(q).sort("last_activity_at", -1).to_list(min(limit, 200))

    # Identities and last messages in two queries, not two per row: an inbox list of
    # 200 threads would otherwise be 400 round trips.
    ids = {r["contact_identity_id"] for r in rows if r.get("contact_identity_id")}
    names: dict[str, str] = {}
    contact: dict[str, dict] = {}
    if ids:
        # Stored as a string, so it has to be converted back to query _id.
        oids = [ObjectId(i) for i in ids if ObjectId.is_valid(i)]
        async for ident in db[IDENTITIES].find({"_id": {"$in": oids}}):
            names[str(ident["_id"])] = ident.get("display_name") or ""
            # On WhatsApp the customer's id is their number, so the team can see and copy it.
            contact[str(ident["_id"])] = {
                "phone": ident.get("external_user_id", "") if ident.get("platform") == "whatsapp" else "",
                "since": ident.get("first_seen_at")}

    off = await labels.reasons(db, brand_ctx.get("brand_id"), rows)
    out = []
    for r in rows:
        last = await db[MESSAGES].find({"conversation_id": str(r["_id"])}) \
            .sort("received_at", -1).limit(1).to_list(1)
        out.append({
            "id": str(r["_id"]),
            "platform": r.get("platform"),
            "kind": r.get("kind"),
            "status": r.get("status"),
            "assignee_id": r.get("assignee_id", ""),
            "tags": r.get("tags", []),
            "last_activity_at": r.get("last_activity_at"),
            "contact_name": names.get(r.get("contact_identity_id", ""), ""),
            "contact_phone": contact.get(r.get("contact_identity_id", ""), {}).get("phone", ""),
            "contact_since": contact.get(r.get("contact_identity_id", ""), {}).get("since"),
            "excerpt": (last[0].get("text") if last else "")[:140],
            # Present only when the provider supplied it (PRD §8.6).
            "source_post_id": r.get("source_post_id", ""),
            "source_ad_id": r.get("source_ad_id", ""),
            # Why Jane stays out of this chat (labels.py), or None.
            "jane_off": off.get(str(r["_id"])),
            "queue": r.get("queue") or "",
            "lead_stage": r.get("lead_stage", ""),
            "lead_value": r.get("lead_value"),
            "lead_interest": r.get("lead_interest", ""),
            "starred": bool(r.get("starred")),
            "notes_count": len(r.get("notes") or []),
            "last_direction": (last[0].get("direction") if last else ""),
            **_agent_view(r),
        })
    return {"conversations": out}


def _agent_view(conv: dict) -> dict:
    """What the agent concluded about a conversation, as the inbox shows it."""
    language = conv.get("language") or ""
    return {
        "intent": conv.get("intent") or "",
        "intent_confidence": conv.get("intent_confidence"),
        "intent_rationale": conv.get("intent_rationale") or "",
        "intent_corrected": bool(conv.get("intent_corrected")),
        "urgency": conv.get("urgency") or "",
        "sentiment": conv.get("sentiment") or "",
        # Only languages validated so far get a label (PRD §5).
        "language": language if language in agent.SHOWN_LANGUAGES else "",
        "exclusions": [agent.EXCLUSIONS[e] for e in conv.get("exclusions") or []
                       if e in agent.EXCLUSIONS],
        "priority": conv.get("priority") or "normal",
        "needs_human": bool(conv.get("needs_human")),
        "handoff_reason": conv.get("handoff_reason") or "",
        # Set when the Onebox gate stopped the AI (no plan, allowance used up, message cap):
        # nothing was labelled or drafted, so the inbox has to say why on its own.
        "ai_blocked": (conv.get("ai_blocked") or "") if conv.get("needs_human") else "",
        "ai_suggestion": conv.get("ai_suggestion"),
        # Jane's Personal/Team suggestion waiting for the owner's answer: {"label", "why"} or None.
        "label_suggestion": ({"label": sug["label"], "why": sug.get("why", "")}
                             if (sug := labels.pending_suggestion(conv)) else None),
        "emotion": conv.get("emotion") or "",
        "situation": conv.get("situation") or "",
        "situation_label": conv.get("situation_label") or "",
        "voice_name": conv.get("voice_name") or "",
        # What people on the team are handling for this customer (team_topics.py), oldest first.
        "team_topics": team_topics.shown(conv),
    }


@router.get("/conversations/{conversation_id}/messages")
async def list_messages(
    conversation_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """One thread. The workspace filter is on the QUERY, not checked afterwards —
    a wrong id must return nothing rather than reveal that it exists."""
    from . import media
    from .whatsapp import shown_text
    rows = await db[MESSAGES].find({
        "workspace_id": brand_ctx.get("brand_id"),
        "conversation_id": conversation_id,
    }).sort("received_at", -1).to_list(500)          # the newest 500, shown oldest first
    rows = agent.oldest_first(rows)
    talking = None
    conv = await db[CONVERSATIONS].find_one({"_id": ObjectId(conversation_id),
                                             "workspace_id": brand_ctx.get("brand_id")}) \
        if ObjectId.is_valid(conversation_id) else None
    if conv:
        history = [{**r, "direction": r.get("direction"), "actor_id": r.get("actor_id", ""), "text": r.get("text", "")}
                   for r in rows]
        talking = agent.who_is_talking(await agent.load_settings(db, brand_ctx.get("brand_id")), conv, history)
    return {"talking": talking, "messages": [{
        "id": str(r["_id"]),
        "direction": r.get("direction"),
        "text": shown_text(r.get("text", "")),
        "edited": bool(r.get("edited")),
        "attachments": [media.for_display(a, recent=_is_recent(r.get("received_at")),
                                          message_id=str(r["_id"]), index=i)
                        for i, a in enumerate(r.get("attachments") or []) if isinstance(a, dict)],
        "delivery": r.get("delivery"),
        "by_agent": r.get("actor_id") == agent.AGENT_ACTOR,
        "from_phone": r.get("actor_id") == labels.PHONE_ACTOR,
        "grounding": r.get("grounding"),
        "provider_timestamp": r.get("provider_timestamp"),
        "received_at": r.get("received_at"),
    } for r in rows]}


@router.post("/admin/ensure-indexes")
async def create_indexes(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """The uniqueness that makes Meta's redelivery harmless. Safe to re-run."""
    await ensure_indexes(db)
    return {"status": "ok"}


@router.post("/conversations/{conversation_id}/team-topics/{topic_id}/done")
async def mark_team_topic_done(
    conversation_id: str,
    topic_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Someone on the team settled one thing they were handling. When nothing else is open, the chat
    no longer waits for a person."""
    if not ObjectId.is_valid(conversation_id):
        raise HTTPException(status_code=404, detail="Conversation not found.")
    conv = await db[CONVERSATIONS].find_one({"_id": ObjectId(conversation_id),
                                             "workspace_id": brand_ctx.get("brand_id")})
    rows = team_topics.mark_done(conv, topic_id) if conv else None
    if rows is None:
        raise HTTPException(status_code=404, detail="That topic is already done or no longer open.")
    changes: dict = {team_topics.FIELD: rows}
    if not team_topics.active({team_topics.FIELD: rows}):
        changes.update(needs_human=False, handoff_reason="", handover=None)
    await db[CONVERSATIONS].update_one({"_id": conv["_id"]}, {"$set": changes})
    return {"status": "ok", "team_topics": team_topics.shown({team_topics.FIELD: rows})}


@router.post("/conversations/{conversation_id}/hand-back")
async def hand_back_to_agent(
    conversation_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Let URI auto-reply in this conversation again, ending a team-member takeover."""
    if not await agent.hand_back(db, brand_ctx.get("brand_id"), conversation_id,
                                 brand_ctx.get("user_id", "")):
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return {"status": "ok"}


class LabelAnswer(BaseModel):
    accept: bool


@router.post("/conversations/{conversation_id}/label-suggestion")
async def answer_label_suggestion(
    conversation_id: str,
    body: LabelAnswer,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Yes (label the chat Personal/Team, Jane stays out) or No (they're a customer, never suggest again)."""
    if not ObjectId.is_valid(conversation_id):
        raise HTTPException(status_code=404, detail="Conversation not found.")
    conv = await labels.answer_suggestion(db, brand_ctx.get("brand_id"), ObjectId(conversation_id), body.accept,
                                          brand_ctx.get("user_id", ""))
    if not conv:
        raise HTTPException(status_code=404, detail="There's no suggestion to answer on this chat.")
    return {"status": "ok", "tags": conv.get("tags") or []}


@router.post("/conversations/{conversation_id}/reply")
async def reply_to_conversation(
    conversation_id: str,
    text: str = Body(..., embed=True),
    idempotency_key: str = Body("", embed=True),
    suggestion_id: str = Body("", embed=True),
    pictures: list = Body([], embed=True),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Send an agent's reply. pictures: photos to send after it, [{item_id, index}] from the catalog or
    [{upload_id}] uploaded by the team (POST .../photo); only this business's own are sent.

    A refusal (closed window, unknown thread) is a 4xx with a reason the composer can
    show. A provider failure is NOT an error here — it is a recorded delivery state,
    because the agent needs to see what happened to their message rather than a stack
    trace.
    """
    workspace_id = brand_ctx.get("brand_id")
    conv = await db[CONVERSATIONS].find_one(
        {"_id": ObjectId(conversation_id), "workspace_id": workspace_id}
    ) if ObjectId.is_valid(conversation_id) else None
    from .accounts import account_for
    from . import pictures as photos
    account = await account_for(db, conv)
    chosen = await photos.resolve(db, workspace_id, pictures)

    try:
        record = await send_reply(
            db, workspace_id, conversation_id, text,
            idempotency_key=idempotency_key,
            actor_id=brand_ctx.get("user_id", ""),
            transport=meta_transport,
            account=account or {},
            pictures=chosen,
        )
    except SendRefused as e:
        raise HTTPException(status_code=409 if e.reason == "window_closed" else 400,
                            detail=e.detail)

    if record.get("delivery") == "accepted":
        kind = await agent.record_outcome(db, workspace_id, conversation_id, suggestion_id, text)
        if kind == "sent_as_is" and record.get("provider_message_id"):
            await db[MESSAGES].update_one(
                {"workspace_id": workspace_id, "conversation_id": conversation_id,
                 "provider_message_id": record["provider_message_id"]},
                {"$set": {"approved_draft": True}})

    return {
        "delivery": record.get("delivery"),
        "provider_message_id": record.get("provider_message_id", ""),
        "failure_reason": record.get("failure_reason", ""),
        "pictures": [{"name": p["name"], "delivery": p["delivery"], "failure_reason": p["failure_reason"]}
                     for p in record.get("pictures") or []],
    }


@router.post("/conversations/{conversation_id}/photo", status_code=201)
async def upload_team_photo(
    conversation_id: str,
    data_url: str = Body(..., embed=True),
    name: str = Body("", embed=True),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """A photo from the team member's own device, to send in this chat: {data_url} of a PNG, JPG or
    WEBP up to 10 MB. Returns {upload_id, url, name}; send it with the reply as pictures=[{upload_id}]."""
    workspace_id = brand_ctx.get("brand_id")
    conv = await db[CONVERSATIONS].find_one(
        {"_id": ObjectId(conversation_id), "workspace_id": workspace_id}
    ) if ObjectId.is_valid(conversation_id) else None
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    from . import pictures as photos
    if not photos.can_send_pictures(conv):
        raise HTTPException(status_code=400, detail="Photos can only be sent in private chats, not comments.")
    head, _, b64 = data_url.partition(",")
    if not head.startswith(("data:image/png;", "data:image/jpeg;", "data:image/jpg;", "data:image/webp;")) or not b64:
        raise HTTPException(status_code=400, detail="Use a PNG, JPG or WEBP photo.")
    import base64 as _b64
    try:
        raw = _b64.b64decode(b64, validate=False)
    except Exception:
        raise HTTPException(status_code=400, detail="That photo couldn't be read.")
    try:
        return await photos.save_team_photo(db, workspace_id, conversation_id, raw, name,
                                            brand_ctx.get("user_id", ""))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/catalog-pictures")
async def catalog_pictures(
    q: str = "",
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Catalog items with photos, for the reply box's Product photo picker: matching `q` first."""
    from . import pictures as photos
    items = await photos.items_with_pictures(db, brand_ctx.get("brand_id"), q[:100])
    return {"items": [{"item_id": str(i["_id"]), "name": i["name"], "caption": photos.caption_for(i),
                       "pictures": photos.item_pictures(i)[:10]} for i in items]}


@router.post("/channels/replace/begin")
async def replace_begin(
    payload: dict = Body(...),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Called before the person connects another account from the inbox, so that the
    accounts the inbox shows for that platform can be swapped for the new one."""
    platform = str(payload.get("platform") or "")
    if platform not in ("instagram", "facebook"):
        raise HTTPException(status_code=400, detail="Platform must be instagram or facebook.")
    return {"replacing": await begin_replace(db, brand_ctx.get("brand_id"), platform)}


@router.post("/channels/replace/finish")
async def replace_finish(
    payload: dict = Body(...),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Called once the new account is connected. The inbox then shows it instead of the
    accounts it showed before; Connected Accounts and publishing are untouched."""
    platform = str(payload.get("platform") or "")
    if platform not in ("instagram", "facebook"):
        raise HTTPException(status_code=400, detail="Platform must be instagram or facebook.")
    return await finish_replace(db, brand_ctx.get("user_id", ""), brand_ctx.get("brand_id"), platform)


@router.post("/channels/link")
async def link_channels(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Register the workspace's connected Pages and Instagram accounts with the inbox.

    Reuses the tokens the user already granted when they connected for publishing —
    prompting for OAuth again would ask them to grant what they have already granted.
    Safe to re-run; a refreshed token updates the existing row rather than adding one.
    """
    workspace_id = brand_ctx.get("brand_id")
    result = await link_workspace_channels(
        db, brand_ctx.get("user_id", ""), workspace_id)
    linked = result["linked"]

    considered = await db[SOCIAL_CONNECTIONS].count_documents(
        {"connection_status": "active", "platform": {"$in": ["instagram", "facebook"]}})

    # When nothing links, say which workspaces THIS user's own connections resolve
    # to. Ids only — no tokens. Without it a zero is indistinguishable from
    # "connected under a brand you are not currently acting as".
    mine: list[dict] = []
    if not linked:
        rows = await db[SOCIAL_CONNECTIONS].find(
            {"user_id": brand_ctx.get("user_id", "")},
            {"platform": 1, "brand_id": 1, "connection_status": 1,
             "page_id": 1, "ig_user_id": 1, "page_access_token": 1},
        ).to_list(50)
        for r in rows:
            mine.append({
                "platform": r.get("platform"),
                "status": r.get("connection_status"),
                "workspace": _workspace_of(r),
                "has_page_id": bool(r.get("page_id")),
                "has_ig_user_id": bool(r.get("ig_user_id")),
                "has_token": bool(r.get("page_access_token")),
            })

    return {
        "linked": len(linked),
        "accounts": linked,
        # So that a zero is diagnosable: no connections at all is a different
        # problem from connections belonging to another workspace.
        "considered": considered,
        "workspace_id": workspace_id,
        "my_connections": mine,
        "page_subscriptions": result["subscriptions"],
    }


@router.get("/channels")
async def list_channels(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """The accounts this workspace has actually connected to the inbox.

    Reports only what is recorded: a channel nobody connected is absent rather
    than shown as connected, and nothing about capability is inferred — a token
    existing is not proof that Meta will accept a reply through it.
    """
    workspace_id = brand_ctx.get("brand_id")
    # Kept in step with Connected Accounts: connecting or disconnecting there is all
    # it takes for the inbox to follow.
    # Never checked, or refused earlier and due another try — a reconnect in Connected
    # Accounts keeps the same account ids, so nothing else would notice it was fixed.
    unchecked = await db[CHANNEL_ACCOUNTS].count_documents(
        {"workspace_id": workspace_id, "platform": {"$in": ["instagram", "facebook"]},
         "$or": [{"subscription": {"$exists": False}},
                 {"subscription.ok": False,
                  "subscription.checked_at": {"$lt": datetime.now(timezone.utc) - timedelta(minutes=2)}}]})
    if unchecked or not await in_sync_with_connections(db, workspace_id):
        try:
            await link_workspace_channels(db, brand_ctx.get("user_id", ""), workspace_id)
        except Exception as e:
            print(f"[Inbox] sync with Connected Accounts failed for {workspace_id}: {e}", flush=True)
    rows = await db[CHANNEL_ACCOUNTS].find({"workspace_id": workspace_id}).to_list(50)

    out = []
    for r in rows:
        # THIS channel's latest activity — the workspace-wide latest message made a
        # channel that had received nothing in weeks read "last event 20 hours ago".
        last_conv = await db[CONVERSATIONS].find(
            {"workspace_id": workspace_id, "channel_account_id": str(r["_id"])},
            {"last_activity_at": 1}).sort("last_activity_at", -1).limit(1).to_list(1)
        # An Instagram/Facebook row is only live while a social connection still backs
        # it; one left over from an old connection keeps a dead token and an
        # unsubscribed Page, so its messages never arrive.
        live = True
        if r.get("platform") in ("instagram", "facebook"):
            ext = str(r.get("external_account_id") or "")
            # Only the connections the inbox links from — an ADS connection to the same
            # Page doesn't deliver its messages.
            live = bool(await db[SOCIAL_CONNECTIONS].find_one(
                {"connection_status": "active", "platform": {"$in": ["instagram", "facebook"]},
                 "$or": [{"ig_user_id": ext}, {"page_id": ext}]}, {"_id": 1}))
        elif r.get("platform") == "whatsapp":
            # The daily check (whatsapp.check_numbers) found Meta no longer lets us reach it.
            live = (r.get("health") or {}).get("kind") != "unreachable"
        health = r.get("health") or {}
        out.append({
            "platform": r.get("platform"),
            "name": r.get("name") or "",
            "external_account_id": r.get("external_account_id"),
            "page_id": r.get("page_id", ""),
            "connected_at": r.get("connected_at"),
            "updated_at": r.get("updated_at"),
            "has_token": bool(r.get("access_token")),
            "last_event_at": (last_conv[0].get("last_activity_at") if last_conv else None),
            "needs_reconnect": not live,
            "subscription_ok": (r.get("subscription") or {}).get("ok"),
            # A problem the daily check found, in plain words (WhatsApp numbers only).
            "health_issue": (health.get("text") or None) if health.get("ok") is False else None,
            "subscription_issue": (subscription_issue((r.get("subscription") or {}).get("error", ""), r.get("name", ""))
                                   if (r.get("subscription") or {}).get("ok") is False else None),
        })
    return {"channels": out}


@router.post("/channels/resubscribe")
async def resubscribe_channels(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Ask Meta again to deliver this workspace's Pages' messages, and say what it answered.

    The one-time subscription made when an account is linked can fail quietly (a token
    missing a permission) and nothing retries it, so a Page can look connected and
    receive nothing. This re-runs it and returns Meta's reply per Page."""
    result = await link_workspace_channels(db, brand_ctx.get("user_id", ""), brand_ctx.get("brand_id"))
    names = {c.get("page_id"): c.get("name", "") for c in
             await db[CHANNEL_ACCOUNTS].find({"workspace_id": brand_ctx.get("brand_id")}).to_list(50)}
    subs = [{**x, "issue": None if x["subscribed"] else subscription_issue(x["error"], names.get(x["page_id"], ""))}
            for x in result["subscriptions"]]
    tokens = {c.get("page_id"): c.get("access_token", "") for c in
              await db[CHANNEL_ACCOUNTS].find({"workspace_id": brand_ctx.get("brand_id")}).to_list(50)}
    from .channels import page_view
    for x in subs:
        x["meta_sees"] = await page_view(x["page_id"], tokens.get(x["page_id"], "")) if tokens.get(x["page_id"]) else {}
    return {"subscriptions": subs}


@router.delete("/channels")
async def unlink_channels(
    platform: str = Query(""),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Stop this workspace's inbox receiving an account's messages, without touching
    its publishing connection. A workspace that no longer uses a Page here must be
    able to give up its claim, or the workspace that does use it gets nothing."""
    if platform and platform not in ("instagram", "facebook", "whatsapp"):
        raise HTTPException(status_code=400, detail="Platform must be instagram, facebook or whatsapp.")
    removed = await release_channels(db, brand_ctx.get("brand_id"), platform=platform)
    return {"removed": removed}


@router.get("/agent/settings")
async def get_agent_settings(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    settings = await agent.load_settings(db, brand_ctx.get("brand_id"))
    return {"settings": settings, "hours_now": agent.hours_now(settings["business_hours"])}


@router.put("/agent/settings")
async def put_agent_settings(
    payload: dict = Body(...),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    saved = await agent.save_settings(
        db, brand_ctx.get("brand_id"), payload, brand_ctx.get("user_id", ""))
    return {"settings": saved, "hours_now": agent.hours_now(saved["business_hours"])}


@router.get("/business-details")
async def get_business_details(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Payments, delivery, returns, location: what Jane tells customers without asking anyone."""
    from app.agents.orders import permissions
    from . import business
    role = await permissions.role_of(db, brand_ctx)
    return {"details": await business.load(db, brand_ctx.get("brand_id")),
            "can_change_payments": await permissions.can_change_payments(db, brand_ctx.get("brand_id"), role),
            "fields": {s: {k: label for k, (label, _) in f.items()} for s, f in business.FIELDS.items()},
            "titles": business.TITLES,
            "method_types": {k: {"title": t, "fields": {f: label for f, (label, _) in fields.items()}}
                             for k, (t, fields, _) in business.METHOD_TYPES.items()}}


@router.put("/business-details")
async def put_business_details(
    payload: dict = Body(...),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    from app.agents.orders import permissions
    from . import business
    role = await permissions.role_of(db, brand_ctx)
    try:
        saved = await business.save(db, brand_ctx.get("brand_id"), payload, brand_ctx.get("user_id", ""),
                                    payments_ok=await permissions.can_change_payments(db, brand_ctx.get("brand_id"), role))
    except business.NotAllowed:
        raise HTTPException(status_code=403, detail="Only the owner can change how customers pay you.")
    return {"details": saved}


@router.get("/setup")
async def get_setup_checklist(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """The "Get Jane ready" checklist, and what customers asked this week that isn't set up."""
    from . import business
    return await business.checklist(db, brand_ctx.get("brand_id"))


@router.get("/overview")
async def get_overview(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """The Messaging Overview: counts, today's orders and money in, Jane's share of replies,
    a 30-day activity series, the recent conversations and orders, setup state and the delivery
    wallet — one read for the whole page, scoped to the caller's workspace."""
    from . import overview
    return await overview.overview(db, brand_ctx.get("brand_id"))


@router.get("/rules")
async def list_automation_rules(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    return {"rules": [rules.public_rule(r) for r in await rules.list_rules(db, brand_ctx.get("brand_id"))]}


@router.get("/rules/ads")
async def ads_for_rules(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """The workspace's launched ads, for limiting a rule to one campaign's ads."""
    rows = await db["jane_ads_meta_campaigns"].find(
        {"brand_id": brand_ctx.get("brand_id")}, {"_id": 0, "campaign_id": 1, "display_name": 1, "ad_ids": 1, "ad_id": 1}
    ).sort("created_at", -1).to_list(100)
    return {"campaigns": [
        {"id": r["campaign_id"], "name": r.get("display_name") or "Campaign",
         "ad_ids": [a for a in dict.fromkeys([*(r.get("ad_ids") or []), r.get("ad_id")]) if a]}
        for r in rows if r.get("campaign_id")]}


@router.post("/rules")
async def create_automation_rule(
    payload: dict = Body(...),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    try:
        return {"rule": await rules.create_rule(db, brand_ctx.get("brand_id"), payload, brand_ctx.get("user_id", ""))}
    except rules.RuleError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.put("/rules/{rule_id}")
async def update_automation_rule(
    rule_id: str,
    payload: dict = Body(...),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    try:
        rule = await rules.update_rule(db, brand_ctx.get("brand_id"), rule_id, payload)
    except rules.RuleError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not rule:
        raise HTTPException(status_code=404, detail="No such rule.")
    return {"rule": rule}


@router.delete("/rules/{rule_id}")
async def delete_automation_rule(
    rule_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    if not await rules.delete_rule(db, brand_ctx.get("brand_id"), rule_id):
        raise HTTPException(status_code=404, detail="No such rule.")
    return {"deleted": True}


# ── Conversation rules: instructions Jane follows while she writes a reply ─────

@router.get("/instructions")
async def list_conversation_rules(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    rows = await instructions.list_instructions(db, brand_ctx.get("brand_id"))
    return {"instructions": [instructions.public(r) for r in rows],
            "limits": {"max": instructions.MAX_INSTRUCTIONS, "max_length": instructions.MAX_LEN}}


@router.post("/instructions")
async def create_conversation_rule(
    payload: dict = Body(...),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    try:
        return {"instruction": await instructions.create(
            db, brand_ctx.get("brand_id"), payload, brand_ctx.get("user_id", ""))}
    except instructions.InstructionError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/instructions/preview")
async def preview_conversation_rules(
    message: str = Body(..., embed=True),
    history: list = Body(default_factory=list, embed=True),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """What Jane would reply to a sample message with the current rules. Nothing is sent."""
    try:
        return await instructions.preview(db, brand_ctx.get("brand_id"), message, history)
    except instructions.InstructionError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.put("/instructions/{instruction_id}")
async def update_conversation_rule(
    instruction_id: str,
    payload: dict = Body(...),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    try:
        row = await instructions.update(db, brand_ctx.get("brand_id"), instruction_id, payload,
                                        brand_ctx.get("user_id", ""))
    except instructions.InstructionError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not row:
        raise HTTPException(status_code=404, detail="No such rule.")
    return {"instruction": row}


@router.delete("/instructions/{instruction_id}")
async def delete_conversation_rule(
    instruction_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    if not await instructions.delete(db, brand_ctx.get("brand_id"), instruction_id):
        raise HTTPException(status_code=404, detail="No such rule.")
    return {"deleted": True}


@router.get("/knowledge/gaps")
async def knowledge_gaps(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Questions Jane couldn't answer from the sources lately, most asked first, with the team's
    own reply when there was one: one click turns each into an approved FAQ."""
    from . import learning
    return {"gaps": await learning.gaps(db, brand_ctx.get("brand_id"))}


@router.get("/site-knowledge")
async def site_knowledge_status(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    from . import site_knowledge
    ws = brand_ctx.get("brand_id")
    out = await site_knowledge.status(db, ws)
    out["website"] = site_knowledge.website_of(await agent._brand_profile(db, ws), await agent.load_settings(db, ws))
    return out


@router.post("/site-knowledge/refresh")
async def site_knowledge_refresh(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Read the business's website again now (after the site changed). Runs in the background."""
    from . import site_knowledge
    ws = brand_ctx.get("brand_id")
    url = site_knowledge.website_of(await agent._brand_profile(db, ws), await agent.load_settings(db, ws))
    if not url:
        raise HTTPException(status_code=400, detail="Add your website to your Brand Playbook first.")
    meta = await site_knowledge.status(db, ws)
    if meta["status"] == "reading":
        return meta
    await db[site_knowledge.META].update_one({"workspace_id": ws}, {"$set": {"status": "reading", "url": url,
                                                                         "started_at": now()}}, upsert=True)
    agent.schedule(site_knowledge.refresh(db, ws, url))
    return await site_knowledge.status(db, ws)


@router.get("/knowledge")
async def list_knowledge(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    return {"entries": await agent.list_knowledge(db, brand_ctx.get("brand_id"))}


def _knowledge_fields(question: str, answer: str) -> dict:
    question, answer = (question or "").strip(), (answer or "").strip()
    if not question or not answer:
        raise HTTPException(status_code=400, detail="A question and an answer are both needed.")
    return {"question": question[:300], "answer": answer[:2000]}


@router.post("/knowledge")
async def create_knowledge(
    question: str = Body(..., embed=True),
    answer: str = Body(..., embed=True),
    approved: bool = Body(True, embed=True),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    doc = {"workspace_id": brand_ctx.get("brand_id"), **_knowledge_fields(question, answer),
           "approved": approved, "created_at": now(), "updated_at": now(),
           "updated_by": brand_ctx.get("user_id", "")}
    res = await db[agent.KNOWLEDGE].insert_one(doc)
    return {"id": str(res.inserted_id)}


@router.put("/knowledge/{entry_id}")
async def update_knowledge(
    entry_id: str,
    question: str = Body(..., embed=True),
    answer: str = Body(..., embed=True),
    approved: bool = Body(True, embed=True),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    if not ObjectId.is_valid(entry_id):
        raise HTTPException(status_code=404, detail="Not found.")
    res = await db[agent.KNOWLEDGE].update_one(
        {"_id": ObjectId(entry_id), "workspace_id": brand_ctx.get("brand_id")},
        {"$set": {**_knowledge_fields(question, answer), "approved": approved,
                  "updated_at": now(), "updated_by": brand_ctx.get("user_id", "")}})
    if not res.matched_count:
        raise HTTPException(status_code=404, detail="Not found.")
    return {"status": "ok"}


@router.delete("/knowledge/{entry_id}")
async def delete_knowledge(
    entry_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    if not ObjectId.is_valid(entry_id):
        raise HTTPException(status_code=404, detail="Not found.")
    res = await db[agent.KNOWLEDGE].delete_one(
        {"_id": ObjectId(entry_id), "workspace_id": brand_ctx.get("brand_id")})
    if not res.deleted_count:
        raise HTTPException(status_code=404, detail="Not found.")
    return {"status": "ok"}


@router.delete("/conversations/{conversation_id}")
async def delete_conversation(
    conversation_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Clear URI's copy of a conversation. The thread on Facebook or Instagram is
    untouched; the customer's next message starts a fresh conversation here."""
    workspace_id = brand_ctx.get("brand_id")
    if not ObjectId.is_valid(conversation_id):
        raise HTTPException(status_code=404, detail="Not found.")
    res = await db[CONVERSATIONS].delete_one(
        {"_id": ObjectId(conversation_id), "workspace_id": workspace_id})
    if not res.deleted_count:
        raise HTTPException(status_code=404, detail="Not found.")
    scoped = {"workspace_id": workspace_id, "conversation_id": conversation_id}
    for name in (MESSAGES, agent.CLASSIFICATIONS, OUTBOX):
        await db[name].delete_many(scoped)
    return {"status": "ok"}


@router.post("/conversations/{conversation_id}/suggestion")
async def regenerate_suggestion(
    conversation_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Draft again — after the knowledge base changed, or for a thread from before the
    agent existed. Never sends."""
    try:
        result = await agent.suggest(db, brand_ctx.get("brand_id"), conversation_id)
    except Exception as e:
        print(f"[InboxAgent] suggestion failed: {type(e).__name__}: {str(e)[:200]}", flush=True)
        raise HTTPException(status_code=503, detail="Couldn't draft a reply right now. Try again.")
    if not result:
        raise HTTPException(status_code=404, detail="Nothing to reply to in this thread yet.")
    await agent.explain(db, brand_ctx.get("brand_id"), result)
    conv = await db[CONVERSATIONS].find_one({"_id": ObjectId(conversation_id)})
    return _agent_view(conv or {})


@router.patch("/conversations/{conversation_id}/classification")
async def correct_classification(
    conversation_id: str,
    intent: str = Body(..., embed=True),
    urgency: Optional[str] = Body(None, embed=True),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    ok = await agent.record_correction(
        db, brand_ctx.get("brand_id"), conversation_id, intent, urgency,
        brand_ctx.get("user_id", ""))
    if not ok:
        raise HTTPException(status_code=400, detail="Unknown conversation or label.")
    conv = await db[CONVERSATIONS].find_one({"_id": ObjectId(conversation_id)})
    return _agent_view(conv or {})


# ── WhatsApp ─────────────────────────────────────────────────────────────────

@router.get("/whatsapp/config")
async def whatsapp_config() -> dict:
    """What the "Connect WhatsApp" popup needs. Nothing secret."""
    return {"app_id": settings.META_APP_ID,
            "config_id": settings.WHATSAPP_EMBEDDED_SIGNUP_CONFIG_ID,
            "graph_version": getattr(settings, "FACEBOOK_API_VERSION", "") or "v21.0",
            "available": bool(settings.META_APP_ID and settings.WHATSAPP_EMBEDDED_SIGNUP_CONFIG_ID)}


@router.post("/whatsapp/connect")
async def whatsapp_connect(
    payload: dict = Body(...),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Finish Embedded Signup: {code, waba_id, phone_number_id, coexistence}.

    Without a code, a number can be connected with an access token the business
    generated for it (or the configured system token) — how URI tests before Meta
    grants the advanced access that clients' numbers need."""
    from . import whatsapp
    waba_id = str(payload.get("waba_id") or "").strip()
    phone_number_id = str(payload.get("phone_number_id") or "").strip()
    if not (waba_id.isdigit() and phone_number_id.isdigit()):
        raise HTTPException(status_code=400, detail="Meta's window closed before a number was chosen. "
                                                    "Please click Connect WhatsApp and finish all the steps.")
    # Without Meta's sign-in code, a number is connected with a token given here or URI's own
    # system token. That token can reach URI's own numbers, so only platform admins may use it:
    # otherwise any customer could attach URI's WhatsApp number to their workspace.
    if not payload.get("code") and not await _is_platform_admin(db, brand_ctx.get("user_id", "")):
        raise HTTPException(status_code=403, detail="Please connect WhatsApp with the Continue with Facebook button.")
    try:
        if payload.get("code"):
            token = await whatsapp.exchange_code(str(payload["code"]))
        elif str(payload.get("access_token") or "").strip():
            # A token the business generated itself (a system user's, or the
            # temporary one on Meta's API Setup page) for its own number.
            token = str(payload["access_token"]).strip()
        elif settings.WHATSAPP_SYSTEM_TOKEN:
            token = settings.WHATSAPP_SYSTEM_TOKEN
        else:
            raise HTTPException(status_code=400, detail="Sign in with Facebook to connect WhatsApp.")
        number = await whatsapp.connect(
            db, brand_ctx.get("brand_id"), token=token, waba_id=waba_id,
            phone_number_id=phone_number_id, coexistence=bool(payload.get("coexistence")),
            actor=brand_ctx.get("user_id", ""))
    except whatsapp.WhatsAppConnectError as e:
        print(f"[Inbox] WhatsApp connect failed for workspace {brand_ctx.get('brand_id')}: {e}", flush=True)
        raise HTTPException(status_code=502, detail=whatsapp.friendly_error(str(e)))
    return {"connected": number}


@router.get("/whatsapp/numbers")
async def whatsapp_numbers(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """This workspace's WhatsApp numbers: Meta's live status in plain words, and when the
    last customer message arrived (the connect screen waits for the first one)."""
    from . import whatsapp
    return {"numbers": await whatsapp.number_status(db, brand_ctx.get("brand_id"))}


@router.get("/whatsapp/contacts")
async def whatsapp_contacts(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """For each number kept in the WhatsApp Business app: has the phone shared who the owner already
    knows? Jane uses that to leave friends, family and old clients alone. No call to Meta."""
    from . import phone_app
    out = []
    async for acc in db[CHANNEL_ACCOUNTS].find({"workspace_id": brand_ctx.get("brand_id"),
                                                "platform": "whatsapp", "coexistence": True}):
        out.append({"external_account_id": acc.get("external_account_id") or "",
                    "name": acc.get("name") or "WhatsApp",
                    "display_phone_number": acc.get("display_phone_number") or "",
                    **await phone_app.contacts_state(db, acc)})
    return {"numbers": out}


@router.post("/whatsapp/contacts/{phone_number_id}/sync")
async def whatsapp_contacts_sync(
    phone_number_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Ask WhatsApp for the phone's contacts and recent chats again. Meta only agrees within a day of
    connecting; otherwise the answer says to reconnect, which asks afresh."""
    from . import phone_app
    acc = await db[CHANNEL_ACCOUNTS].find_one({"workspace_id": brand_ctx.get("brand_id"), "platform": "whatsapp",
                                               "external_account_id": phone_number_id})
    if not acc:
        raise HTTPException(status_code=404, detail="That WhatsApp number isn't connected.")
    if not acc.get("coexistence"):
        raise HTTPException(status_code=400, detail="This number is used only in Uri Social, so there's no phone to read contacts from.")
    sync = await phone_app.ask_for_contacts(phone_number_id, acc.get("access_token") or "")
    if sync.get("asked"):
        await db[CHANNEL_ACCOUNTS].update_one({"_id": acc["_id"]}, {"$set": {"phone_sync": sync}})
    ok = bool(sync.get("asked")) and all(sync.get(k) == "asked" for k in phone_app.SYNCS)
    if ok:
        message = "Asked WhatsApp for your contacts and recent chats. They usually arrive within a few minutes."
    elif sync.get("why") == "not_signed_up":
        message = "Uri can't receive contacts right now. Please try again later."
    else:
        message = ("WhatsApp only shares contacts in the first day after a number is connected. Reconnect "
                   "WhatsApp once (choose \"Keep using the WhatsApp Business app\") and they'll come in.")
    return {"ok": ok, "message": message, **await phone_app.contacts_state(db, {**acc, **({"phone_sync": sync} if sync.get("asked") else {})})}


async def _is_platform_admin(db, user_id: str) -> bool:
    """A Uri Social platform admin (ADMIN_EMAILS or the users.is_admin flag)."""
    if not user_id:
        return False
    from app.routers.admin_router import _is_admin_email
    query: dict = {"$or": [{"userId": user_id}, {"user_id": user_id}]}
    if ObjectId.is_valid(user_id):
        query["$or"].append({"_id": ObjectId(user_id)})
    user = await db["users"].find_one(query, {"email": 1})
    return bool(user and user.get("email") and await _is_admin_email(user["email"], db))


async def _whatsapp_conversation(db, workspace_id: str, conversation_id: str) -> tuple[dict, dict]:
    if not ObjectId.is_valid(conversation_id):
        raise HTTPException(status_code=404, detail="Not found.")
    conv = await db[CONVERSATIONS].find_one({"_id": ObjectId(conversation_id), "workspace_id": workspace_id})
    if not conv or conv.get("platform") != "whatsapp":
        raise HTTPException(status_code=404, detail="Not a WhatsApp conversation.")
    from .accounts import account_for
    account = await account_for(db, conv)
    if not account:
        raise HTTPException(status_code=409, detail="This WhatsApp number is no longer connected.")
    return conv, account


@router.get("/conversations/{conversation_id}/whatsapp-templates")
async def whatsapp_templates(
    conversation_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    from . import whatsapp
    _, account = await _whatsapp_conversation(db, brand_ctx.get("brand_id"), conversation_id)
    try:
        return {"templates": await whatsapp.list_templates(account)}
    except whatsapp.WhatsAppConnectError as e:
        raise HTTPException(status_code=502, detail=f"WhatsApp: {e}")


@router.post("/conversations/{conversation_id}/whatsapp-template")
async def send_whatsapp_template(
    conversation_id: str,
    payload: dict = Body(...),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Send an approved template — the only message WhatsApp allows after 24 hours."""
    from . import whatsapp
    workspace_id = brand_ctx.get("brand_id")
    conv, account = await _whatsapp_conversation(db, workspace_id, conversation_id)
    name, language = str(payload.get("name") or ""), str(payload.get("language") or "en")
    params = [str(p) for p in (payload.get("params") or [])][:10]
    if not name:
        raise HTTPException(status_code=400, detail="Pick a template.")
    templates = {t["name"]: t for t in await whatsapp.list_templates(account)}
    if name not in templates:
        raise HTTPException(status_code=400, detail="That template isn't approved for this number.")
    preview = templates[name]["body"]
    for i, p in enumerate(params, start=1):
        preview = preview.replace("{{%d}}" % i, p)

    async def transport(conv_, account_, text_):
        return await whatsapp.send_template(account_, conv_.get("external_thread_id") or "", name, language, params)

    try:
        record = await send_reply(
            db, workspace_id, conversation_id, preview,
            idempotency_key=str(payload.get("idempotency_key") or f"tpl:{conversation_id}:{name}:{now().isoformat()}"),
            actor_id=brand_ctx.get("user_id", ""), transport=transport, account=account, template=True)
    except SendRefused as e:
        raise HTTPException(status_code=409, detail=e.detail)
    return {"delivery": record.get("delivery"), "failure_reason": record.get("failure_reason", "")}
