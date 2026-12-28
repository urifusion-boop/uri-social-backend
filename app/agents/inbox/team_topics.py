"""
Unified Inbox — what the team has in a chat.

Jane passes a TOPIC to a person, not the whole chat: "Ada's bag came with a broken handle" goes to the
team while Jane keeps answering everything else, like a front desk while a manager sorts a complaint.
Each topic keeps what the customer wanted and what the team has told them since, so a reply from the
team doesn't wipe it: Jane stays in line with what a person said and never answers that topic herself.

Stored on the conversation as "team_topics", newest last:
  {id, title, summary, reason, status, opened_at, last_at, team_said: [{text, at}], done_at}
status: "with_team" (nobody has replied yet), "team_replied", "done".
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

FIELD = "team_topics"
WITH_TEAM, TEAM_REPLIED, DONE = "with_team", "team_replied", "done"
# A topic nobody touched for this long is no longer one Jane keeps in mind.
STALE_AFTER = timedelta(days=7)
KEEP = 8                 # topics kept per chat (done ones are dropped first)
KEEP_SAID = 4            # the team's latest lines kept per topic
SAID_LIMIT = 400


def _aware(at: Any) -> Optional[datetime]:
    if not isinstance(at, datetime):
        return None
    return at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at


def _now() -> datetime:
    return datetime.now(timezone.utc)


def topics(conv: Optional[dict]) -> list[dict]:
    return [dict(t) for t in ((conv or {}).get(FIELD) or []) if isinstance(t, dict)]


def active(conv: Optional[dict], at: Optional[datetime] = None) -> list[dict]:
    """Topics the team still has, oldest first."""
    at = at or _now()
    return [t for t in topics(conv) if t.get("status") != DONE
            and (_aware(t.get("last_at")) or at) > at - STALE_AFTER]


def _trim(rows: list[dict]) -> list[dict]:
    while len(rows) > KEEP:
        done = next((i for i, t in enumerate(rows) if t.get("status") == DONE), 0)
        rows.pop(done)
    return rows


def noted(conv: Optional[dict], *, title: str, summary: str, reason: str, new: bool,
          at: Optional[datetime] = None) -> list[dict]:
    """The topics after Jane passed something to the team. A message that only adds to or chases the
    newest open topic updates it; something new opens its own."""
    at = at or _now()
    rows = topics(conv)
    still = active({FIELD: rows}, at)
    if still and not new:
        latest = still[-1]
        for t in rows:
            if t.get("id") == latest.get("id"):
                t["summary"] = (summary or t.get("summary", ""))[:900]
                t["last_at"] = at
                if t.get("status") == TEAM_REPLIED:
                    t["status"] = WITH_TEAM      # the customer is back on it: the team has it again
        return rows
    rows.append({"id": uuid.uuid4().hex[:12], "title": (title or "")[:80], "summary": (summary or "")[:900],
                 "reason": (reason or "")[:200], "status": WITH_TEAM, "opened_at": at, "last_at": at,
                 "team_said": []})
    return _trim(rows)


def team_replied(conv: Optional[dict], text: str, at: Optional[datetime] = None) -> list[dict]:
    """A person on the team wrote to the customer: kept on the topic they were most likely answering
    (the newest one still open), so Jane knows what the customer has been told."""
    at = at or _now()
    rows = topics(conv)
    text = (text or "").strip()
    still = active({FIELD: rows}, at)
    if not still or not text:
        return rows
    latest = still[-1]
    for t in rows:
        if t.get("id") == latest.get("id"):
            t["team_said"] = (list(t.get("team_said") or []) + [{"text": text[:SAID_LIMIT], "at": at}])[-KEEP_SAID:]
            t["status"] = TEAM_REPLIED
            t["last_at"] = at
    return rows


def all_done(conv: Optional[dict], at: Optional[datetime] = None) -> list[dict]:
    """The chat was settled (marked resolved, or labelled Personal): nothing is with the team any more."""
    at = at or _now()
    rows = topics(conv)
    for t in rows:
        if t.get("status") != DONE:
            t["status"], t["done_at"] = DONE, at
    return rows


def settle_latest(conv: Optional[dict], at: Optional[datetime] = None) -> list[dict]:
    """The team settled what they were handling: the newest open topic is done."""
    at = at or _now()
    rows = topics(conv)
    still = active({FIELD: rows}, at)
    if still:
        for t in rows:
            if t.get("id") == still[-1].get("id"):
                t["status"], t["done_at"] = DONE, at
    return rows


def recently_settled(conv: Optional[dict], at: Optional[datetime] = None) -> list[dict]:
    at = at or _now()
    return [t for t in topics(conv) if t.get("status") == DONE and t.get("team_said")
            and (_aware(t.get("done_at")) or at) > at - STALE_AFTER]


def for_jane(conv: Optional[dict], at: Optional[datetime] = None) -> str:
    """What the team has, in words for Jane's prompt ("with_the_team"), or ""."""
    lines = []
    for t in recently_settled(conv, at)[-2:]:
        said = [s.get("text", "") for s in t.get("team_said") or [] if s.get("text")]
        lines.append(f"- Settled by the team: {t.get('title') or 'A question'}. They told the customer: "
                     + " / ".join(f'"{s}"' for s in said[-2:]))
    for t in active(conv, at):
        line = f"- {t.get('title') or 'A question'}: {t.get('summary') or ''}".strip()
        said = [s.get("text", "") for s in t.get("team_said") or [] if s.get("text")]
        if said:
            line += " The team has already told the customer: " + " / ".join(f'"{s}"' for s in said[-2:])
        else:
            line += " Nobody on the team has replied about this yet."
        lines.append(line)
    return "\n".join(lines)


def mark_done(conv: Optional[dict], topic_id: str, at: Optional[datetime] = None) -> Optional[list[dict]]:
    """Someone on the team marked one topic done in the app. None when there is no such open topic."""
    at = at or _now()
    rows = topics(conv)
    hit = next((t for t in rows if t.get("id") == topic_id and t.get("status") != DONE), None)
    if not hit:
        return None
    hit["status"], hit["done_at"] = DONE, at
    return rows


def shown(conv: Optional[dict], at: Optional[datetime] = None) -> list[dict]:
    """The open topics as the chat screen shows them, oldest first."""
    return [{"id": t.get("id", ""), "title": t.get("title") or "A question", "summary": t.get("summary", ""),
             "status": t.get("status", WITH_TEAM), "opened_at": t.get("opened_at"), "last_at": t.get("last_at"),
             "team_said": [s for s in t.get("team_said") or [] if s.get("text")][-KEEP_SAID:]}
            for t in active(conv, at)]
