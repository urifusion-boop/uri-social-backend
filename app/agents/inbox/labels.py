"""
Unified Inbox — who Jane may reply to (PRD "Label Management & AI Response Rules", 11 Dec 2026).

A conversation's labels (its "tags") decide first: Personal is always left to people, Existing
Customers / Clients is left to people unless the business turns Jane on for it, and any other label
can be turned off. Then the business's choice of who Jane replies to: everyone, only new people, or
only people who came from an ad. A number used for private chats too needs that second part, because
a friend's first message arrives before anybody could label it.

Checked before Jane reads a message (agent.process_inbound) and again at the one place every
automatic message goes through (send.send_reply), so no rule, welcome message or reply gets past it.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from .entities import CONVERSATIONS, MESSAGES, Direction, Kind, Platform, now

PREFS = "inbox_desk_prefs"
PEOPLE = "inbox_people"                 # phone numbers the business already knows

PERSONAL = "Personal"
CLIENTS = "Existing Customers / Clients"
TEAM = "Team"                           # colleagues, staff and contractors writing about the business's own work
AD_LEAD = "Ad lead"                     # put on a chat by the system when Meta says an ad opened it
NEW_DEFAULTS = (CLIENTS, PERSONAL, TEAM)
OFF_BY_DEFAULT = (CLIENTS, TEAM)        # Jane stays out unless the business turns her on for the label

# Jane labels a chat herself only when she is this sure (0-100) it is personal or team, and only once:
# if the owner takes the label off, she never puts it back.
AUTO_SURE = 80
AUTO_LABELS = {"personal": PERSONAL, "team": TEAM}

EVERYONE, NEW_PEOPLE, ADS_ONLY = "everyone", "new_people", "ads_only"
AUDIENCES = (EVERYONE, NEW_PEOPLE, ADS_ONLY)

AGENT_ACTOR = "uri-agent"
PHONE_ACTOR = "whatsapp_app"            # a reply typed in the WhatsApp Business app on the phone
MAX_PEOPLE = 500


def same(a: Any, b: Any) -> bool:
    return str(a or "").strip().lower() == str(b or "").strip().lower()


def has(conv: Optional[dict], label: str) -> bool:
    return any(same(t, label) for t in (conv or {}).get("tags") or [])


def locked(label: str) -> bool:
    """Personal can't be switched on: those chats are never Jane's."""
    return same(label, PERSONAL)


def allows(label: str, rules: list[dict]) -> bool:
    """May Jane reply in a chat with this label?"""
    if locked(label):
        return False
    for r in rules or []:
        if same(r.get("label"), label):
            return bool(r.get("jane"))
    return not any(same(label, x) for x in OFF_BY_DEFAULT)


def clean_rules(raw: Any) -> list[dict]:
    """[{"label", "jane"}], one per label. Personal is never stored as on."""
    out: list[dict] = []
    for r in raw if isinstance(raw, list) else []:
        label = str((r or {}).get("label") or "").strip()[:40] if isinstance(r, dict) else ""
        if label and not any(same(label, x["label"]) for x in out):
            out.append({"label": label, "jane": bool(r.get("jane")) and not locked(label)})
    return out[:60]


def phone(value: Any) -> str:
    """A number as WhatsApp writes it: digits with the country code. 0803… is a Nigerian number."""
    digits = re.sub(r"\D", "", str(value or ""))
    if digits.startswith("00"):
        digits = digits[2:]
    elif digits.startswith("0") and len(digits) == 11:
        digits = "234" + digits[1:]
    return digits if 8 <= len(digits) <= 15 else ""


# ── The decision ─────────────────────────────────────────────────────────────

def reason_for(conv: dict, prefs: dict, known: set[str], handled: set[str]) -> Optional[dict]:
    """{"code", "label", "text"} when Jane must stay out of this chat, else None.
    known: numbers saved on the phone or chatted with there. handled: chats a person has replied in."""
    rules = prefs.get("label_rules") or []
    auto = (conv.get("auto_label") or {}).get("label")
    for tag in conv.get("tags") or []:
        if not allows(tag, rules):
            text = f"this chat is labelled {tag}"
            if auto and same(auto, tag):
                text = (f"Jane labelled this chat {tag} because it looked like a "
                        f"{'private' if same(tag, PERSONAL) else 'team'} chat. Change the label if they're a customer")
            return {"code": "personal" if locked(tag) else "label", "label": tag, "text": text, "auto": bool(auto and same(auto, tag))}
    audience = prefs.get("jane_replies_to") or EVERYONE
    # A public comment isn't a private chat, and "Hand back to Jane" is the owner choosing this one chat.
    if audience == EVERYONE or (conv.get("kind") or Kind.DM.value) != Kind.DM.value or conv.get("agent_resumed_at"):
        return None
    if conv.get("source_ad_id"):
        return None
    if audience == ADS_ONLY:
        return {"code": "not_from_ad", "label": "", "text": "they didn't come from one of your ads"}
    if conv.get("platform") == Platform.WHATSAPP.value and str(conv.get("external_thread_id") or "") in known:
        return {"code": "known", "label": "", "text": "you already know this person (they're in your WhatsApp)"}
    if str(conv.get("_id")) in handled:
        return {"code": "handled", "label": "", "text": "someone on your side has been chatting with them"}
    return None


async def reasons(db, workspace_id: str, convs: list[dict]) -> dict[str, dict]:
    """reason_for, for many chats at once: {conversation id: reason} for those Jane stays out of."""
    prefs = await db[PREFS].find_one({"workspace_id": workspace_id}) or {}
    known: set[str] = set()
    handled: set[str] = set()
    if prefs.get("jane_replies_to") == NEW_PEOPLE:
        numbers = [str(c.get("external_thread_id") or "") for c in convs if c.get("platform") == Platform.WHATSAPP.value]
        if numbers:
            async for p in db[PEOPLE].find({"workspace_id": workspace_id, "phone": {"$in": numbers}}):
                if p.get("saved") or p.get("chatted"):
                    known.add(p["phone"])
        handled = {str(i) for i in await db[MESSAGES].distinct("conversation_id", {
            "workspace_id": workspace_id, "conversation_id": {"$in": [str(c["_id"]) for c in convs]},
            "direction": Direction.OUTBOUND.value, "actor_id": {"$nin": [AGENT_ACTOR, "", None]},
            "approved_draft": {"$ne": True}, "automatic": {"$ne": True}})}
    out = {}
    for c in convs:
        why = reason_for(c, prefs, known, handled)
        if why:
            out[str(c["_id"])] = why
    return out


async def quiet(db, workspace_id: str, conv: Optional[dict]) -> Optional[dict]:
    """Why Jane must stay out of this chat right now, or None."""
    if not conv or not conv.get("_id"):
        return None
    return (await reasons(db, workspace_id, [conv])).get(str(conv["_id"]))


def blocks(why: Optional[dict], order_update: bool = False) -> bool:
    """Must an automatic message be stopped? An update about an order the customer placed still goes
    to a client ("your order is on its way"), never to a chat labelled Personal."""
    return bool(why) and (not order_update or why["code"] == "personal")


# ── Jane's own judgement ─────────────────────────────────────────────────────

def suggestion_for(conv: Optional[dict], cls: dict) -> str:
    """The label Jane should SUGGEST for this chat (Personal or Team), or "". She never puts it on herself:
    the owner decides (decision of 15 Dec 2026). Only when the message check is sure the person is family,
    a friend or a colleague rather than a customer, and never where the owner or an ad has already said
    otherwise: a labelled chat, a chat from an ad, one handed back to Jane, a public comment, or one where
    the owner already said "No, it's a customer"."""
    label = AUTO_LABELS.get(str(cls.get("relationship") or ""))
    if not label or not conv:
        return ""
    try:
        sure = int(cls.get("relationship_sure") or 0)
    except (TypeError, ValueError):
        sure = 0
    if sure < AUTO_SURE:
        return ""
    if conv.get("tags") or conv.get("source_ad_id") or conv.get("agent_resumed_at") or conv.get("label_suggestion_dismissed"):
        return ""
    if (conv.get("kind") or Kind.DM.value) != Kind.DM.value:
        return ""
    return label


def pending_suggestion(conv: Optional[dict]) -> Optional[dict]:
    """The suggestion still waiting for the owner's answer, or None (answered, or the chat got a label)."""
    sug = (conv or {}).get("label_suggestion") or None
    if not sug or not sug.get("label") or (conv or {}).get("tags"):
        return None
    return sug


def suggestion_text(sug: dict) -> str:
    kind = "private" if same(sug["label"], PERSONAL) else "team"
    return (f"Jane thinks this is a {kind} chat, so she held her reply. Mark it {sug['label']}, "
            f"or tap \"No, it's a customer\" and send her draft")


async def suggest(db, conv: dict, label: str, why: str = "") -> bool:
    """Record Jane's suggestion once. False if the chat was labelled or answered meanwhile."""
    res = await db[CONVERSATIONS].update_one(
        {"_id": conv["_id"], "label_suggestion": {"$in": [None, {}]}, "label_suggestion_dismissed": {"$ne": True},
         "$or": [{"tags": {"$exists": False}}, {"tags": None}, {"tags": {"$size": 0}}]},
        {"$set": {"label_suggestion": {"label": label, "why": str(why or "")[:300], "at": now()}}})
    return bool(res.modified_count)


async def answer_suggestion(db, workspace_id: str, conv_id: Any, accept: bool, actor: str) -> Optional[dict]:
    """The owner's answer. Yes: the chat gets the label and Jane stays out for good. No: no label, Jane
    never suggests one for this chat again, and her held draft waits for the owner to send.
    Returns the updated chat, or None when there is no such chat or nothing to answer."""
    conv = await db[CONVERSATIONS].find_one({"_id": conv_id, "workspace_id": workspace_id})
    sug = pending_suggestion(conv)
    if not sug:
        return None
    answer = {"label": sug["label"], "accepted": bool(accept), "by": actor, "at": now()}
    if accept:
        update = {"$set": {"tags": [sug["label"]], "label_suggestion_answer": answer,
                           "needs_human": False, "handoff_reason": ""},
                  "$unset": {"label_suggestion": "", "ai_suggestion": ""}}
    else:
        update = {"$set": {"label_suggestion_dismissed": True, "label_suggestion_answer": answer,
                           "handoff_reason": "You said they're a customer: check Jane's draft below and send it"},
                  "$unset": {"label_suggestion": ""}}
    await db[CONVERSATIONS].update_one({"_id": conv["_id"]}, update)
    return await db[CONVERSATIONS].find_one({"_id": conv["_id"]})


# ── People the business already knows ────────────────────────────────────────

async def note_person(db, workspace_id: str, number: str, **fields) -> None:
    number = phone(number)
    if number:
        await db[PEOPLE].update_one({"workspace_id": workspace_id, "phone": number},
                                    {"$set": {**fields, "updated_at": now()}, "$setOnInsert": {"added_at": now()}},
                                    upsert=True)


async def starting_labels(db, workspace_id: str, platform: str, thread_id: str, from_ad: bool) -> list[str]:
    """The labels a brand-new chat starts with."""
    out = [AD_LEAD] if from_ad else []
    if platform == Platform.WHATSAPP.value:
        person = await db[PEOPLE].find_one({"workspace_id": workspace_id, "phone": thread_id})
        if (person or {}).get("label"):
            out.insert(0, person["label"])
    return out


async def list_people(db, workspace_id: str) -> list[dict]:
    rows = await db[PEOPLE].find({"workspace_id": workspace_id, "label": {"$nin": ["", None]}}) \
        .sort("added_at", -1).to_list(MAX_PEOPLE)
    return [{"phone": r["phone"], "name": r.get("name") or "", "label": r["label"]} for r in rows]


async def add_people(db, workspace_id: str, entries: list[dict], label: str) -> int:
    """Label people by number before they write, and any chat they already have."""
    n = 0
    for e in entries[:MAX_PEOPLE]:
        number = phone(e.get("phone"))
        if not number:
            continue
        before = await db[PEOPLE].find_one({"workspace_id": workspace_id, "phone": number}) or {}
        name = str(e.get("name") or "").strip()[:80]
        await note_person(db, workspace_id, number, label=label, **({"name": name} if name else {}))
        chat = {"workspace_id": workspace_id, "platform": Platform.WHATSAPP.value, "external_thread_id": number}
        if before.get("label") and not same(before["label"], label):
            await db[CONVERSATIONS].update_many(chat, {"$pull": {"tags": before["label"]}})
        await db[CONVERSATIONS].update_many(chat, {"$addToSet": {"tags": label}})
        n += 1
    return n


async def remove_person(db, workspace_id: str, number: str) -> bool:
    row = await db[PEOPLE].find_one({"workspace_id": workspace_id, "phone": phone(number)})
    if not row or not row.get("label"):
        return False
    await db[PEOPLE].update_one({"_id": row["_id"]}, {"$set": {"label": "", "updated_at": now()}})
    await db[CONVERSATIONS].update_many(
        {"workspace_id": workspace_id, "platform": Platform.WHATSAPP.value, "external_thread_id": row["phone"]},
        {"$pull": {"tags": row["label"]}})
    return True


def read_people(text: Any) -> list[dict]:
    """"Gloria 0803 123 4567" per line (or separated by commas) → [{"name", "phone"}]."""
    out = []
    for line in re.split(r"[\n,;]+", str(text or "")):
        m = re.search(r"\+?\d[\d\s().-]{6,}\d", line)
        if m and phone(m.group(0)):
            out.append({"phone": phone(m.group(0)), "name": (line[:m.start()] + line[m.end():]).strip(" :-–—\t")})
    return out


async def create_indexes(db) -> None:
    await db[PEOPLE].create_index([("workspace_id", 1), ("phone", 1)], unique=True, name="uniq_person")
