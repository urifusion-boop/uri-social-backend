"""
Unified Inbox — WhatsApp, through Meta's WhatsApp Cloud API.

A business connects its number with Meta's Embedded Signup (the "Connect WhatsApp"
popup): it logs in with Facebook, picks or creates its WhatsApp Business account and
confirms the number. We get back a short-lived code plus the WhatsApp Business
Account (WABA) and phone-number ids, exchange the code for a business token,
subscribe this app to the WABA's webhooks, and register the number as an inbox
channel — the same shape as an Instagram or Facebook channel, so the agent, Brand
Voice, auto-replies and escalations all work on it unchanged.

Messages arrive on the same Meta webhook as Instagram and Messenger, under the object
"whatsapp_business_account". A WhatsApp conversation is keyed by the customer's
WhatsApp id (their number), and the phone-number id is what routes it to a workspace.

The 24-hour rule is WhatsApp's too: free-form replies only within 24 hours of the
customer's last message, approved templates after that.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timezone
from typing import Any, Optional

import httpx

from app.core.config import settings

from .entities import CHANNEL_ACCOUNTS, MESSAGES, OUTBOX, Platform, now
from .ingest import ad_text

TIMEOUT = httpx.Timeout(20.0)
OBJECT = "whatsapp_business_account"

# What a non-text message shows in the inbox until media is fetched.
_PLACEHOLDERS = {
    "image": "[Photo]", "video": "[Video]", "audio": "[Voice note]", "document": "[Document]",
    "sticker": "[Sticker]", "location": "[Location]", "contacts": "[Contact card]",
    "reaction": "[Reaction]", "button": "", "interactive": "", "order": "[Order]",
    "revoke": "[Message deleted]",
}


def _graph() -> str:
    return f"https://graph.facebook.com/{getattr(settings, 'FACEBOOK_API_VERSION', '') or 'v21.0'}"


def _ts(value: Any) -> Optional[datetime]:
    try:
        return datetime.fromtimestamp(int(value), timezone.utc)
    except (TypeError, ValueError):
        return None


# Messages WhatsApp shows only on the phone and never passes to business apps: it sends type
# "unsupported", with the kind (when it says) in `unsupported.type` or the error's details.
_UNSUPPORTED_KINDS = (
    (("view_once", "view once", "viewonce"), "a view-once photo or video"),
    (("video_note", "video note", "ptv", "round"), "a round video note"),
    (("poll",), "a poll"),
    (("event",), "an event invite"),
    (("album", "media_group"), "several photos or videos at once"),
    (("contact",), "a contact card"),
)
UNSUPPORTED_NOTE = ("[Sent {what} that WhatsApp only shows on the phone. Open WhatsApp on your phone to see it.]")


def unsupported_note(m: dict) -> str:
    """What the team reads instead of "[unsupported]": what it probably was, and where to see it."""
    errs = m.get("errors") or []
    hint = " ".join(str(x) for x in [(m.get("unsupported") or {}).get("type"),
                                      *[(e or {}).get("details") or (e or {}).get("message") or ""
                                        for e in errs]] if x).lower()
    what = next((label for keys, label in _UNSUPPORTED_KINDS if any(k in hint for k in keys)),
                "something (such as a view-once photo, a video note or a poll)")
    return UNSUPPORTED_NOTE.format(what=what)


def shown_text(text: str) -> str:
    """Messages saved before these notes existed read the same way as new ones."""
    t = (text or "").strip()
    if t == "[unsupported]":
        return UNSUPPORTED_NOTE.format(what="something (such as a view-once photo, a video note or a poll)")
    if t == "[edit]":
        return "[Edited an earlier message. Open WhatsApp on your phone to see the new wording.]"
    return text


def _edit_of(m: dict) -> tuple[str, dict]:
    """An edited message: the id of the message it changes, and the new message (shapes vary)."""
    e = m.get("edit") or {}
    original = e.get("original_message_id") or e.get("message_id") or e.get("id") \
        or (m.get("context") or {}).get("id") or ""
    new = e.get("message") if isinstance(e.get("message"), dict) else e
    return str(original), new


def _text_of(m: dict) -> str:
    kind = m.get("type") or ""
    if kind == "text":
        return (m.get("text") or {}).get("body") or ""
    if kind in ("image", "video", "document"):
        caption = (m.get(kind) or {}).get("caption") or ""
        return f"{_PLACEHOLDERS[kind]} {caption}".strip()
    if kind == "button":
        return (m.get("button") or {}).get("text") or ""
    if kind == "interactive":
        i = m.get("interactive") or {}
        reply = i.get("button_reply") or i.get("list_reply") or {}
        return reply.get("title") or ""
    if kind == "reaction":
        return f"Reacted {(m.get('reaction') or {}).get('emoji') or ''}".strip()
    if kind == "unsupported":
        return unsupported_note(m)
    if kind == "edit":
        new = _edit_of(m)[1]
        if new.get("type") and new.get("type") != "edit":
            return _text_of(new)
        return (new.get("text") or {}).get("body") if isinstance(new.get("text"), dict) else (new.get("text") or "")
    if kind == "location":
        loc = m.get("location") or {}
        return f"[Location] {loc.get('name') or ''} {loc.get('address') or ''}".strip()
    return _PLACEHOLDERS.get(kind, f"[{kind or 'message'}]")


def _button_of(m: dict) -> str:
    """Which of Uri's own buttons was tapped, "" for anything else."""
    from .rich import tapped
    i = m.get("interactive") or {}
    return tapped((i.get("button_reply") or i.get("list_reply") or {}).get("id")) if m.get("type") == "interactive" else ""


def parse(payload: dict) -> list[dict]:
    """Customer messages in a WhatsApp webhook, as the inbox's normalised events."""
    events: list[dict] = []
    if payload.get("object") != OBJECT:
        return events
    for entry in payload.get("entry") or []:
        for ch in entry.get("changes") or []:
            if ch.get("field") != "messages":
                continue
            v = ch.get("value") or {}
            phone_number_id = str((v.get("metadata") or {}).get("phone_number_id") or "")
            names = {c.get("wa_id"): (c.get("profile") or {}).get("name") or ""
                     for c in v.get("contacts") or []}
            for m in v.get("messages") or []:
                wa_id = str(m.get("from") or "")
                if not (phone_number_id and wa_id and m.get("id")):
                    continue
                media_kind = m.get("type") if m.get("type") in ("image", "video", "audio", "document", "sticker") else ""
                ref = m.get("referral") or {}
                events.append({
                    "type": "dm",
                    "external_account_id": phone_number_id,
                    "external_user_id": wa_id,
                    "external_thread_id": wa_id,
                    # A WhatsApp id is the customer's number; shown when they have no
                    # profile name, rather than looking one up that doesn't exist.
                    "display_name": names.get(wa_id) or f"+{wa_id}",
                    "provider_message_id": str(m["id"]),
                    "text": _text_of(m),
                    "button": _button_of(m),
                    "attachments": [{"type": media_kind, "media_id": (m.get(media_kind) or {}).get("id"),
                                     "mime_type": (m.get(media_kind) or {}).get("mime_type"),
                                     # A document's own name, so the team sees "invoice.pdf".
                                     **({"filename": (m.get(media_kind) or {})["filename"]}
                                        if (m.get(media_kind) or {}).get("filename") else {})}]
                    if media_kind else [],
                    "provider_timestamp": _ts(m.get("timestamp")),
                    # A Click-to-WhatsApp ad says which ad opened the chat.
                    "source_ad_id": str(ref.get("source_id") or "") if ref.get("source_type") == "ad" else "",
                    "source_ad_text": ad_text(ref.get("headline"), ref.get("body"))
                    if ref.get("source_type") == "ad" else "",
                    # Nothing Jane can read or answer: the team sees the note, Jane stays quiet.
                    **({"no_reply": "unsupported"} if m.get("type") == "unsupported" else {}),
                    # A changed message replaces the one it edits, instead of arriving as "[edit]".
                    **({"edit_of": _edit_of(m)[0]} if m.get("type") == "edit" else {}),
                    **({"revoke_of": str((m.get("revoke") or {}).get("original_message_id") or "")}
                       if m.get("type") == "revoke" else {}),
                })
    return events


def statuses(payload: dict) -> list[dict]:
    """Delivery updates for messages we sent: sent, delivered, read, failed."""
    out: list[dict] = []
    if payload.get("object") != OBJECT:
        return out
    for entry in payload.get("entry") or []:
        for ch in entry.get("changes") or []:
            for s in (ch.get("value") or {}).get("statuses") or []:
                errs = s.get("errors") or []
                out.append({"id": str(s.get("id") or ""), "status": s.get("status") or "",
                            "at": _ts(s.get("timestamp")),
                            "error": (errs[0].get("title") or errs[0].get("message") or "") if errs else ""})
    return out


async def apply_statuses(db, payload: dict) -> int:
    """Record what WhatsApp says happened to our replies. A 'failed' is surfaced on the
    message — WhatsApp accepted it, then could not deliver it (e.g. the 24-hour window)."""
    n = 0
    for s in statuses(payload):
        if not s["id"]:
            continue
        update = {"provider_status": s["status"], "provider_status_at": s["at"] or now()}
        if s["status"] == "failed":
            update["failure_reason"] = s["error"] or "WhatsApp couldn't deliver this message"
        res = await db[MESSAGES].update_one({"provider_message_id": s["id"]}, {"$set": update})
        await db[OUTBOX].update_one({"provider_message_id": s["id"]}, {"$set": update})
        n += res.modified_count
    return n


# ── Connecting a number ──────────────────────────────────────────────────────

class WhatsAppConnectError(Exception):
    def __init__(self, message: str = "", *, status: int = 0, code: Any = None, transient: bool = False):
        super().__init__(message)
        self.status = status = status if isinstance(status, int) else 0
        self.code = code
        # Meta busy, rate-limited or down: says nothing about whether the number still works.
        self.transient = transient or status >= 500 or code in _TRANSIENT_CODES


# Meta's "try again later" codes: unknown/service errors, throttling, rate limits.
_TRANSIENT_CODES = {1, 2, 4, 17, 32, 341, 613, 80007, 130429, 131016}


async def _call(client: httpx.AsyncClient, method: str, path: str, token: str, **kw) -> dict:
    params = {**(kw.pop("params", None) or {}), "access_token": token}
    r = await client.request(method, f"{_graph()}/{path.lstrip('/')}", params=params, **kw)
    try:
        body = r.json()
    except ValueError:
        body = {"error": {"message": r.text[:200]}}
    if "error" in body:
        err = body["error"]
        raise WhatsAppConnectError(err.get("error_user_msg") or err.get("message") or "Meta refused the request",
                                   status=r.status_code, code=err.get("code"),
                                   transient=bool(err.get("is_transient")))
    return body


async def exchange_code(code: str) -> str:
    """The Embedded Signup code → a business integration token for this client."""
    if not (settings.META_APP_ID and settings.META_APP_SECRET):
        raise WhatsAppConnectError("WhatsApp connection isn't configured (META_APP_ID / META_APP_SECRET).")
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        r = await client.get(f"{_graph()}/oauth/access_token", params={
            "client_id": settings.META_APP_ID, "client_secret": settings.META_APP_SECRET, "code": code})
    body = r.json()
    if not body.get("access_token"):
        err = body.get("error") or {}
        raise WhatsAppConnectError(err.get("message") or "Meta didn't return a token for that sign-in.")
    return body["access_token"]


async def connect(db, workspace_id: str, *, token: str, waba_id: str, phone_number_id: str,
                  coexistence: bool = False, actor: str = "") -> dict:
    """Make this number an inbox channel for the workspace. Safe to re-run."""
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        # Messages for this WABA come to our webhook only once the app is subscribed.
        await _call(client, "POST", f"{waba_id}/subscribed_apps", token)
        number = await _call(client, "GET", phone_number_id, token, params={
            "fields": "display_phone_number,verified_name,code_verification_status,quality_rating"})
        pin = ""
        # A number moved onto the Cloud API must be registered once; one still used in
        # the WhatsApp Business app alongside us (coexistence) must not be.
        if not coexistence:
            pin = f"{secrets.randbelow(10**6):06d}"
            try:
                await _call(client, "POST", f"{phone_number_id}/register", token,
                            json={"messaging_product": "whatsapp", "pin": pin})
            except WhatsAppConnectError as e:
                # Already registered is fine; anything else is a real failure.
                if "already" not in str(e).lower():
                    raise
                pin = ""

    row = {
        "workspace_id": workspace_id,
        "platform": Platform.WHATSAPP.value,
        "external_account_id": phone_number_id,
        "page_id": "",
        "waba_id": waba_id,
        "access_token": token,
        "name": number.get("verified_name") or number.get("display_phone_number") or "WhatsApp",
        "display_phone_number": number.get("display_phone_number") or "",
        "quality_rating": number.get("quality_rating") or "",
        "coexistence": coexistence,
        "health": {"ok": True, "kind": "", "text": "", "detail": "", "checked_at": now(), "since": now()},
        "updated_at": now(),
        "connected_by": actor,
    }
    if pin:
        row["registration_pin"] = pin
    if coexistence:
        # Who the owner already knows, so Jane can leave them alone. Meta allows asking once, within a
        # day of connecting.
        from . import phone_app
        row["phone_sync"] = await phone_app.ask_for_contacts(phone_number_id, token)
    await db[CHANNEL_ACCOUNTS].update_one(
        {"workspace_id": workspace_id, "platform": Platform.WHATSAPP.value,
         "external_account_id": phone_number_id},
        {"$set": row, "$setOnInsert": {"connected_at": now()}}, upsert=True)
    from .channels import prune_stale_claims
    await prune_stale_claims(db, workspace_id, phone_number_id)
    return {k: row[k] for k in ("name", "display_phone_number", "external_account_id", "quality_rating")}


# ── Plain-English errors ─────────────────────────────────────────────────────

# Meta's own wording, matched loosely, → what the business owner should do. Order matters:
# the first match wins. Anything unmatched falls back to a general message plus Meta's text.
_FRIENDLY = [
    (("authorization code has been used", "code has expired", "invalid verification code format",
      "error validating verification code"),
     "That sign-in has expired. Please click Connect WhatsApp and go through Meta's window again."),
    (("already registered", "registered with another", "account already exists", "is already in use",
      "already connected"),
     "This number is already connected to another WhatsApp service. Disconnect it there first "
     "(or choose \"Keep using the WhatsApp Business app\" if it's in the app on your phone), then try again."),
    (("two step verification pin", "two-step verification", "pin mismatch"),
     "This number has a WhatsApp two-step verification PIN. Turn it off in WhatsApp Manager "
     "(Phone numbers → Settings → Two-step verification), then connect again."),
    (("business verification", "not verified", "verify your business"),
     "Meta needs your business to be verified before this number can be used. Verify it in "
     "Meta Business Settings → Security Centre, then connect again."),
    (("display name", "name_status", "name is not approved"),
     "Meta hasn't approved this number's display name yet. You can connect again once it's approved "
     "in WhatsApp Manager."),
    (("permission", "not authorized", "does not have permission", "missing permissions"),
     "Uri Social wasn't given access to this WhatsApp account. Connect again and, in Meta's window, "
     "make sure the business and the number are both selected."),
    (("rate limit", "too many", "request limit"),
     "Meta is busy right now. Please wait a minute and try again."),
]


def friendly_error(raw: str) -> str:
    text = (raw or "").lower()
    for needles, message in _FRIENDLY:
        if any(n in text for n in needles):
            return message
    return ("Meta couldn't connect this number" + (f": {raw.strip().rstrip('.')}." if raw and raw.strip() else ".")
            + " Please try again, or contact support if it keeps happening.")


# ── How a connected number is doing ──────────────────────────────────────────

_PHONE_FIELDS = ("display_phone_number,verified_name,name_status,quality_rating,"
                 "messaging_limit_tier,status,code_verification_status")
_PHONE_FIELDS_MIN = "display_phone_number,verified_name,quality_rating"

_DAILY_LIMIT = {"TIER_50": "50", "TIER_250": "250", "TIER_1K": "1,000", "TIER_10K": "10,000",
                "TIER_100K": "100,000", "TIER_UNLIMITED": "unlimited"}


def describe_number(info: dict) -> list[dict]:
    """What a business owner needs to know about their number, in plain words.
    Each line: {"level": "ok"|"warn"|"bad", "text": ...}."""
    lines: list[dict] = []
    name = info.get("verified_name") or ""
    name_status = str(info.get("name_status") or "").upper()
    if name_status in ("APPROVED", "AVAILABLE_WITHOUT_REVIEW"):
        lines.append({"level": "ok", "text": f"Business name \"{name}\" is approved."})
    elif name_status in ("PENDING_REVIEW", "NONE", ""):
        if name_status:
            lines.append({"level": "warn", "text": f"Meta is still reviewing the business name \"{name}\". "
                          "You can receive and reply to messages meanwhile; the name shows once approved."})
    elif name_status in ("DECLINED", "EXPIRED"):
        lines.append({"level": "bad", "text": f"Meta declined the business name \"{name}\". "
                      "Change it in WhatsApp Manager so customers see your name."})
    quality = str(info.get("quality_rating") or "").upper()
    if quality == "GREEN":
        lines.append({"level": "ok", "text": "Message quality is good."})
    elif quality == "YELLOW":
        lines.append({"level": "warn", "text": "Message quality is dropping: customers have blocked or reported "
                      "some messages. Send fewer unsolicited messages."})
    elif quality == "RED":
        lines.append({"level": "bad", "text": "Message quality is low. Meta may limit this number; "
                      "stop sending promotional messages for a while."})
    limit = _DAILY_LIMIT.get(str(info.get("messaging_limit_tier") or "").upper())
    if limit:
        lines.append({"level": "ok", "text": f"Can start conversations with {limit} new customers a day "
                      "(replies to customers who message you first are not limited)."})
    status = str(info.get("status") or "").upper()
    if status in ("FLAGGED", "RESTRICTED", "BANNED", "DISCONNECTED", "OFFLINE"):
        lines.append({"level": "bad", "text": f"Meta reports this number as {status.lower()}. "
                      "Check it in WhatsApp Manager, then reconnect it here."})
    return lines


async def _fetch_number(acc: dict) -> tuple[dict, str, bool]:
    """Meta's view of a connected number → (info, problem, transient). problem is empty when
    Meta answered; transient means Meta was busy or down, so nothing is known either way."""
    token, pn = acc.get("access_token") or "", acc.get("external_account_id") or ""
    if not (token and pn):
        return {}, "No access to this number is saved", False
    problem, transient = "", False
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        for fields in (_PHONE_FIELDS, _PHONE_FIELDS_MIN):
            try:
                return await _call(client, "GET", pn, token, params={"fields": fields}), "", False
            except WhatsAppConnectError as e:
                problem, transient = str(e), e.transient
                if transient:
                    break
            except httpx.HTTPError:
                problem, transient = "Meta didn't answer", True
                break
    return {}, problem, transient


_CANT_REACH = "Uri Social can't reach this number at Meta any more."
_UNREACHABLE = _CANT_REACH + " Please reconnect it."


def health_of(info: dict, problem: str) -> dict:
    """What the daily check stores on the number: ok, or the one problem the owner must fix."""
    if problem:
        return {"ok": False, "kind": "unreachable", "text": _CANT_REACH, "detail": problem[:300]}
    bad = [l["text"] for l in describe_number(info) if l["level"] == "bad"]
    if bad:
        return {"ok": False, "kind": "meta_problem", "text": bad[0], "detail": ""}
    return {"ok": True, "kind": "", "text": "", "detail": ""}


async def check_numbers(db, *, notify: bool = True) -> dict:
    """Daily: ask Meta about every connected WhatsApp number, save the result on the number,
    and tell the owner (email + in-app) the first time a number stops working — once per
    problem, not every day. Meta being busy or down is never reported as a broken number."""
    from .agent import _owner_of
    from app.services import brand_notifier
    counts = {"checked": 0, "ok": 0, "broken": 0, "unknown": 0, "notified": 0, "recovered": 0}
    base = (settings.WEB_APP_URL or "https://www.urisocial.com").strip("'\"").rstrip("/")
    async for acc in db[CHANNEL_ACCOUNTS].find({"platform": Platform.WHATSAPP.value}):
        counts["checked"] += 1
        info, problem, transient = await _fetch_number(acc)
        if transient:
            counts["unknown"] += 1
            continue
        health = health_of(info, problem)
        before = acc.get("health") or {}
        health["checked_at"] = now()
        health["since"] = (before.get("since") if before.get("kind") == health["kind"] and before.get("since")
                           else now())
        if health["ok"]:
            counts["ok"] += 1
            counts["recovered"] += int(before.get("ok") is False)
        else:
            counts["broken"] += 1
        await db[CHANNEL_ACCOUNTS].update_one({"_id": acc["_id"]}, {"$set": {"health": health}})
        # Tell the owner only when this problem is new (not on every daily run).
        if health["ok"] or not notify or (before.get("ok") is False and before.get("kind") == health["kind"]):
            continue
        workspace_id = acc.get("workspace_id") or ""
        user_id = await _owner_of(db, workspace_id) if workspace_id else ""
        if not user_id:
            continue
        number = acc.get("display_phone_number") or acc.get("name") or "your number"
        try:
            await brand_notifier.notify(
                db, user_id, workspace_id, "inbox_channel_problem",
                title=f"Your WhatsApp number {number} needs attention",
                message=(f"{health['text']} Customer messages to {number} won't reach Onebox until it's fixed. "
                         "Open Onebox → Settings → Connections and click Reconnect."),
                link=f"{base}/workspace/?tab=messages",
                metadata={"platform": "whatsapp", "external_account_id": acc.get("external_account_id"),
                          "kind": health["kind"]},
                dedupe_key=f"whatsapp:{acc.get('external_account_id')}:{health['kind']}", dedupe_hours=24 * 7)
            counts["notified"] += 1
        except Exception as e:  # one owner's alert failing must not stop the others' checks
            print(f"[WhatsApp] health alert failed for {workspace_id}: {e}", flush=True)
    return counts


async def number_status(db, workspace_id: str) -> list[dict]:
    """Every WhatsApp number this workspace has connected, with its live status from Meta
    and when its last customer message arrived (so the screen can confirm it's working)."""
    from bson import ObjectId
    from .entities import CONVERSATIONS, Direction
    out: list[dict] = []
    async for acc in db[CHANNEL_ACCOUNTS].find({"workspace_id": workspace_id, "platform": Platform.WHATSAPP.value}):
        pn = acc.get("external_account_id") or ""
        info, problem, transient = await _fetch_number(acc)
        if not transient:
            # Looking is checking: a number that works again clears the Reconnect warning now,
            # not at tomorrow's daily check.
            health = {**health_of(info, problem), "checked_at": now()}
            prev = acc.get("health") or {}
            health["since"] = prev.get("since") if prev.get("kind") == health["kind"] and prev.get("since") else now()
            await db[CHANNEL_ACCOUNTS].update_one({"_id": acc["_id"]}, {"$set": {"health": health}})
        conv_ids = [str(c["_id"]) async for c in db[CONVERSATIONS].find(
            {"workspace_id": workspace_id, "channel_account_id": str(acc["_id"])}, {"_id": 1})]
        last = None
        if conv_ids:
            last = await db[MESSAGES].find_one(
                {"workspace_id": workspace_id, "conversation_id": {"$in": conv_ids + [ObjectId(i) for i in conv_ids]},
                 "direction": Direction.INBOUND.value},
                sort=[("received_at", -1)], projection={"received_at": 1})
        lines = describe_number(info) if info else []
        if problem and not transient:
            lines.insert(0, {"level": "bad", "text": _UNREACHABLE})
        elif transient:
            lines.insert(0, {"level": "warn", "text": "Meta didn't answer just now, so this status may be out of date."})
        out.append({
            "external_account_id": pn,
            "name": info.get("verified_name") or acc.get("name") or "WhatsApp",
            "display_phone_number": info.get("display_phone_number") or acc.get("display_phone_number") or "",
            "coexistence": bool(acc.get("coexistence")),
            "connected_at": acc.get("connected_at"),
            "last_customer_message_at": (last or {}).get("received_at"),
            "needs_reconnect": bool(problem) and not transient,
            "status": lines,
        })
    return out


# ── Sending ──────────────────────────────────────────────────────────────────

async def _send(account: dict, payload: dict) -> str:
    from .send import ProviderTimeout
    token = account.get("access_token") or ""
    phone_number_id = account.get("external_account_id") or ""
    if not (token and phone_number_id):
        raise Exception("the WhatsApp number this chat came in on isn't connected any more. "
                        "Open Onebox → Settings → Connections and reconnect it, then send again")
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            r = await client.post(f"{_graph()}/{phone_number_id}/messages",
                                  params={"access_token": token},
                                  json={"messaging_product": "whatsapp", **payload})
    except (httpx.TimeoutException, httpx.TransportError) as e:
        raise ProviderTimeout(str(e)) from e
    body = r.json() if r.content else {}
    if r.status_code >= 400 or "error" in body:
        err = body.get("error") or {}
        if err.get("code") == 131047:
            raise Exception("More than 24 hours since the customer's last message — send a template instead")
        raise Exception(f"WhatsApp rejected the message: {err.get('message') or r.status_code}")
    return ((body.get("messages") or [{}])[0]).get("id") or ""


async def send_text(account: dict, to: str, text: str, extras: Optional[dict] = None) -> str:
    """With something to tap when there is one (rich.py). If WhatsApp won't take that, the words go on their own."""
    from . import rich
    from .send import ProviderTimeout
    card = rich.whatsapp(text, extras or {})
    if card:
        try:
            return await _send(account, {"to": to, "type": "interactive", "interactive": card})
        except ProviderTimeout:
            raise                                   # it may have arrived: never say it twice
        except Exception as e:
            print(f"[Inbox] sent without its button: {str(e)[:200]}", flush=True)
    return await _send(account, {"to": to, "type": "text", "text": {"body": text, "preview_url": True}})


async def send_template(account: dict, to: str, name: str, language: str,
                        params: Optional[list[str]] = None, link_end: str = "") -> str:
    """link_end: what goes at the end of the template's button link, for one that has such a button."""
    template: dict[str, Any] = {"name": name, "language": {"code": language}}
    if params:
        template["components"] = [{"type": "body",
                                   "parameters": [{"type": "text", "text": p} for p in params]}]
    if link_end:
        template.setdefault("components", []).append({"type": "button", "sub_type": "url", "index": "0",
                                                      "parameters": [{"type": "text", "text": link_end}]})
    return await _send(account, {"to": to, "type": "template", "template": template})


async def list_templates(account: dict) -> list[dict]:
    """The WABA's approved templates — the only thing that may go out after 24 hours."""
    waba_id, token = account.get("waba_id") or "", account.get("access_token") or ""
    if not (waba_id and token):
        return []
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        body = await _call(client, "GET", f"{waba_id}/message_templates", token, params={
            "fields": "name,language,status,category,components", "limit": 100})
    out = []
    for t in body.get("data") or []:
        if t.get("status") != "APPROVED":
            continue
        body_c = next((c for c in t.get("components") or [] if c.get("type") == "BODY"), {})
        text = body_c.get("text") or ""
        out.append({"name": t["name"], "language": t.get("language"), "category": t.get("category"),
                    "body": text, "variables": text.count("{{")})
    return out
