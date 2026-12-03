"""Jane learns from the business's own team.

- When a person sends Jane's draft as-is, edits it, or writes their own reply, that reply is kept
  next to the customer's message. The closest ones become examples Jane follows next time: the
  team's facts and wording, not a model's guess.
- Questions Jane couldn't answer from the sources are gathered into "suggested FAQs" (with the
  team's own reply when there is one), so the owner can approve an answer in one click and Jane
  answers that question herself from then on.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from .site_knowledge import rank

CLASSIFICATIONS = "inbox_classifications"
MESSAGES = "inbox_messages"
EXAMPLE_POOL = 300
MAX_EXAMPLES = 3
GAP_WINDOW = timedelta(days=45)


async def examples(db, workspace_id: str, text: str, k: int = MAX_EXAMPLES) -> list[dict]:
    """The team's past replies to the messages most like this one: [{"customer", "reply"}]."""
    rows = await db[CLASSIFICATIONS].find(
        {"workspace_id": workspace_id, "outcome.sent_text": {"$exists": True, "$ne": ""},
         "message_text": {"$exists": True, "$ne": ""}},
        {"message_text": 1, "outcome": 1}).sort("created_at", -1).to_list(EXAMPLE_POOL)
    pool = [{"title": "", "url": "", "text": r["message_text"], "reply": r["outcome"]["sent_text"]} for r in rows]
    return [{"customer": c["text"][:300], "reply": c["reply"][:500]} for c in rank(pool, text, k)]


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", (text or "").lower()).strip()[:120]


async def gaps(db, workspace_id: str, limit: int = 30) -> list[dict]:
    """Questions Jane couldn't answer from the sources lately, most asked first."""
    since = datetime.now(timezone.utc) - GAP_WINDOW
    rows = await db[CLASSIFICATIONS].find(
        {"workspace_id": workspace_id, "created_at": {"$gte": since}, "draft.unanswered": True},
        {"message_text": 1, "message_id": 1, "outcome": 1, "created_at": 1}).sort("created_at", -1).to_list(400)
    # Older rows have no message_text: read the message itself.
    missing = [r["message_id"] for r in rows if not r.get("message_text") and r.get("message_id")]
    if missing:
        from bson import ObjectId
        ids = [ObjectId(m) for m in missing[:200] if ObjectId.is_valid(m)]
        texts = {str(m["_id"]): m.get("text", "") async for m in
                 db[MESSAGES].find({"_id": {"$in": ids}}, {"text": 1})}
        for r in rows:
            r.setdefault("message_text", texts.get(r.get("message_id", ""), ""))
    out: dict[str, dict] = {}
    for r in rows:
        q = (r.get("message_text") or "").strip()
        if len(q) < 4:
            continue
        g = out.setdefault(_key(q), {"question": q[:300], "count": 0, "last_asked": r.get("created_at"),
                                     "team_reply": ""})
        g["count"] += 1
        sent = ((r.get("outcome") or {}).get("sent_text") or "").strip()
        if sent and not g["team_reply"]:
            g["team_reply"] = sent[:600]
    ranked = sorted(out.values(), key=lambda g: (-g["count"], -(g["last_asked"].timestamp() if g["last_asked"] else 0)))
    return ranked[:limit]
