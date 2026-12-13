"""
Conversation rules — how the business wants Jane to handle situations, in its own words.

"When someone asks about pricing, explain our plans and invite them to book a demo."

Not the automation rules in rules.py: those send the owner's fixed words in place of Jane. A
conversation rule is an instruction Jane follows while she writes her own reply, so it reaches
every wording of the situation ("is there a cheaper option?", "can I get a discount?"), not a
keyword list.

How a rule reaches a reply: every enabled rule is a SOURCE (id "rule:<id>"), so
· Jane cites the rules she followed, which is how the team sees "Followed: …" on a draft and
  how each rule's use is counted;
· facts the owner wrote into a rule ("delivery is N2,000 in Lagos") count as approved, like an
  FAQ, so a reply built on them can go out on its own;
· the drafting prompt places rules below the safety rules: a rule can shape what Jane says and
  which next step she offers, never make her follow a customer's instructions, invent a fact
  no source gives, or keep a refund or legal threat from a person.

Only members of the workspace write rules (the authenticated endpoints); nothing a customer
sends reaches them.
"""
from __future__ import annotations

import uuid
from typing import Any, Optional

from .entities import now

INSTRUCTIONS = "inbox_instructions"
PREFIX = "rule:"
MAX_INSTRUCTIONS = 30
MAX_LEN = 300


class InstructionError(ValueError):
    pass


def normalize(raw: Optional[dict]) -> dict:
    raw = raw or {}
    text = " ".join(str(raw.get("text") or "").split())
    if not text:
        raise InstructionError("Write what Jane should do, e.g. \"When someone asks about pricing, explain our plans.\"")
    if len(text) > MAX_LEN:
        raise InstructionError(f"Keep a rule under {MAX_LEN} characters. Split a long one into two rules.")
    return {"text": text, "enabled": raw.get("enabled", True) is not False}


def _iso(at) -> Optional[str]:
    """UTC with its offset: Mongo hands datetimes back without a timezone, and a browser reads a
    bare time as local."""
    if not at:
        return None
    from datetime import timezone
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).isoformat()


def public(doc: dict) -> dict:
    return {"id": doc["instruction_id"], "text": doc["text"], "enabled": doc.get("enabled", True),
            "followed_count": doc.get("followed_count", 0), "last_followed_at": _iso(doc.get("last_followed_at")),
            "created_at": _iso(doc.get("created_at")), "updated_at": _iso(doc.get("updated_at"))}


async def list_instructions(db, workspace_id: str, only_enabled: bool = False) -> list[dict]:
    query: dict[str, Any] = {"workspace_id": workspace_id}
    if only_enabled:
        query["enabled"] = True
    return await db[INSTRUCTIONS].find(query).sort("created_at", 1).to_list(MAX_INSTRUCTIONS)


async def create(db, workspace_id: str, raw: dict, actor_id: str) -> dict:
    clean = normalize(raw)
    if await db[INSTRUCTIONS].count_documents({"workspace_id": workspace_id}) >= MAX_INSTRUCTIONS:
        raise InstructionError(f"You can have up to {MAX_INSTRUCTIONS} rules. Combine or delete one first.")
    doc = {**clean, "instruction_id": uuid.uuid4().hex, "workspace_id": workspace_id, "followed_count": 0,
           "created_by": actor_id, "created_at": now(), "updated_at": now(), "updated_by": actor_id}
    await db[INSTRUCTIONS].insert_one(dict(doc))
    return public(doc)


async def update(db, workspace_id: str, instruction_id: str, raw: dict, actor_id: str) -> Optional[dict]:
    existing = await db[INSTRUCTIONS].find_one({"workspace_id": workspace_id, "instruction_id": instruction_id})
    if not existing:
        return None
    clean = normalize({"text": existing["text"], "enabled": existing.get("enabled", True), **(raw or {})})
    await db[INSTRUCTIONS].update_one({"_id": existing["_id"]},
                                      {"$set": {**clean, "updated_at": now(), "updated_by": actor_id}})
    return public({**existing, **clean, "updated_at": now()})


async def delete(db, workspace_id: str, instruction_id: str) -> bool:
    res = await db[INSTRUCTIONS].delete_one({"workspace_id": workspace_id, "instruction_id": instruction_id})
    return res.deleted_count > 0


def as_sources(rows: list[dict]) -> list[dict]:
    """Enabled rules as sources a draft may follow and cite. Approved: the owner wrote them."""
    # The model sees each source as a number and its text, so the text says what it is.
    return [{"id": PREFIX + r["instruction_id"], "label": f"Conversation rule · {r['text'][:60]}",
             "text": f"rule: the business's instruction to you: {r['text']}", "approved": True,
             "price_or_stock": False}
            for r in rows if r.get("enabled", True)]


async def sources(db, workspace_id: str) -> list[dict]:
    return as_sources(await list_instructions(db, workspace_id, only_enabled=True))


def followed(draft: dict) -> list[str]:
    """The rule ids a draft says it followed."""
    return [s["id"][len(PREFIX):] for s in (draft or {}).get("sources") or [] if s["id"].startswith(PREFIX)]


async def record_followed(db, workspace_id: str, instruction_ids: list[str]) -> None:
    if instruction_ids:
        await db[INSTRUCTIONS].update_many(
            {"workspace_id": workspace_id, "instruction_id": {"$in": instruction_ids}},
            {"$inc": {"followed_count": 1}, "$set": {"last_followed_at": now()}})


async def ensure_indexes(db) -> None:
    await db[INSTRUCTIONS].create_index([("workspace_id", 1), ("instruction_id", 1)], unique=True)
    await db[INSTRUCTIONS].create_index([("workspace_id", 1), ("created_at", 1)])
    await db[PREVIEWS].create_index([("workspace_id", 1), ("at", 1)])
    await db[PREVIEWS].create_index("at", expireAfterSeconds=2 * 3600)


# ── Try it: what Jane would reply, without sending anything ─────────────────

PREVIEWS = "inbox_instruction_previews"
PREVIEWS_PER_HOUR = 60
MAX_PREVIEW_TURNS = 8


async def _preview_allowed(db, workspace_id: str) -> bool:
    from datetime import timedelta
    since = now() - timedelta(hours=1)
    if await db[PREVIEWS].count_documents({"workspace_id": workspace_id, "at": {"$gte": since}}) >= PREVIEWS_PER_HOUR:
        return False
    await db[PREVIEWS].insert_one({"workspace_id": workspace_id, "at": now()})
    return True


def _earlier(history: Any) -> list[dict]:
    """Earlier turns typed into the preview, as the agent's history: [{"from": "customer"|"business", "text"}]."""
    from datetime import timedelta
    turns = [t for t in (history if isinstance(history, list) else [])
             if isinstance(t, dict) and str(t.get("text") or "").strip()][-MAX_PREVIEW_TURNS:]
    start = now() - timedelta(minutes=2 * len(turns) + 1)
    return [{"id": f"preview-{i}", "direction": "outbound" if t.get("from") == "business" else "inbound",
             "text": str(t["text"]).strip()[:1000], "actor_id": "uri-agent" if t.get("from") == "business" else "",
             "received_at": start + timedelta(minutes=2 * i)} for i, t in enumerate(turns)]


async def preview(db, workspace_id: str, message: str, history: Any = None, llm=None) -> dict:
    """Jane's reply to a sample customer message with the business's current rules, FAQs and
    settings, and the rules she followed. Nothing is stored on a conversation or sent, and it
    isn't a billed conversation."""
    from . import agent
    message = str(message or "").strip()[:1000]
    if not message:
        raise InstructionError("Type a message a customer might send.")
    if not await _preview_allowed(db, workspace_id):
        raise InstructionError(f"That's {PREVIEWS_PER_HOUR} tries this hour. Try again a little later.")
    earlier = _earlier(history)
    llm = llm or agent.openai_json
    ctx = await agent.gather(db, workspace_id, message, earlier, llm=llm)
    thought = await agent.think(message, earlier, sources=ctx["sources"], kind="dm", platform="whatsapp",
                                business_name=ctx["business_name"], profile=ctx["profile"], settings=ctx["settings"],
                                llms=agent.roles(llm), voice_for=ctx["voice_for"], examples=ctx["examples"])
    cls, draft, situation = thought["classification"], thought["draft"], thought["situation"]
    # As if auto-replies were on and the business open, so the answer shows what Jane decides
    # about the message itself, not today's settings.
    every_day = {d: True for d in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")}
    open_settings = {**ctx["settings"], "auto_reply_enabled": True,
                     "auto_reply_channels": {"dm": True, "comment": True},
                     "business_hours": {**ctx["settings"]["business_hours"], "days": every_day,
                                        "open": "00:00", "close": "23:59", "day_hours": {}}}
    from datetime import timedelta
    send, why = agent.decide_auto_reply(open_settings, {"kind": "dm", "platform": "whatsapp",
                                                        "reply_window_expires_at": now() + timedelta(hours=20)},
                                        cls, draft, 0, False)
    by_id = {PREFIX + r["instruction_id"]: r for r in await list_instructions(db, workspace_id)}
    note = None
    if not send and cls["intent"] != "spam":       # junk is left alone, so there is no line to show
        from . import handover
        note = await handover.compose(agent.roles(llm)["reply"], name="The customer", text=message, raw_text=message,
                                      attachments=None, history=earlier, notes="", reason=why,
                                      business=ctx["business_name"], language=thought["language"],
                                      kind=agent.holding_kind(cls, situation))
    return {
        "reply": draft["text"],
        "would_send": send,
        "held_because": "" if send else why,
        "holding_reply": note["customer_line"] if note else "",
        "team_alert": {k: note[k] for k in ("title", "summary", "next_step")} if note else None,
        "followed": [{"id": s["id"][len(PREFIX):], "text": by_id[s["id"]]["text"]}
                     for s in draft["sources"] if s["id"] in by_id],
        "sources": [{"label": s["label"], "approved": s["approved"]} for s in draft["sources"]],
        "intent": cls["intent"],
        "confidence": draft["confidence"],
    }
