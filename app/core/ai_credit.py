"""
The OpenAI account running out of credit, told apart from an ordinary AI hiccup.

Two jobs:

1. `is_out_of_credit(error)` recognises the error. OpenAI used to send
   "insufficient_quota"; on 2026-12-01 staging got "Error code: 429 - You have no credits
   remaining. Add credits to continue using the API ..." with no such code in it, so every
   check that looked only for "insufficient_quota" missed it: no admin alert, no email, and
   the AI features failed silently.

2. `unavailable_message(db, usual)` picks what the owner reads when Jane couldn't do
   something. An ordinary failure keeps the usual "try again shortly". When the account is
   out of credit, trying again can't help until the team tops it up, so the owner is told
   it's on our side and the team already knows (the out-of-credit platform alert).
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Optional

ALERT_KIND = "openai_insufficient_quota"  # the platform alert AIService raises
# The alert is refreshed on every failed call, so a recent one means it's still happening.
PAUSED_WINDOW = timedelta(minutes=15)

AI_PAUSED = ("Jane is paused on our side right now. It isn't anything you did: our team has been "
             "alerted and is fixing it.")
NOT_CHARGED = " You haven't been charged."

_OUT_OF_CREDIT = re.compile(
    r"insufficient_quota|no credits remaining|exceeded your current quota|check your plan and billing",
    re.IGNORECASE)


def is_out_of_credit(error) -> bool:
    """True when an OpenAI error (or its text) says the account has no credit left."""
    return bool(_OUT_OF_CREDIT.search(str(error or "")))


async def ai_paused(db) -> bool:
    """True when the out-of-credit alert was raised in the last few minutes and no admin
    has marked it fixed since."""
    try:
        doc = await db["platform_alerts"].find_one({"kind": ALERT_KIND, "dismissed_at": None})
    except Exception:  # noqa: BLE001 — never let the check break the error path it serves
        return False
    seen: Optional[datetime] = (doc or {}).get("last_seen")
    if not isinstance(seen, datetime):
        return False
    now = datetime.now(timezone.utc) if seen.tzinfo else datetime.utcnow()
    return now - seen <= PAUSED_WINDOW


async def unavailable_message(db, usual: str, *, error=None, not_charged: bool = False) -> str:
    """`usual` for an ordinary failure; the "paused on our side" message when the OpenAI
    account is out of credit. `not_charged` adds that the owner wasn't charged, for the
    flows that only charge once something is made."""
    if is_out_of_credit(error) or await ai_paused(db):
        return AI_PAUSED + (NOT_CHARGED if not_charged else "")
    return usual
