"""Answer a message when the business next opens.

A message that arrives while the business is closed is held with the reason 'Outside business hours'
(agent.OUTSIDE_HOURS) and its conversation is flagged ``awaiting_open``. This sweep, run every few
minutes, finds those chats whose business is now open and runs Jane's normal reply on their latest
message — so a customer who wrote at 11pm is answered at 9am, instead of being left for a person.
"""
from __future__ import annotations

from typing import Optional

from app.agents.inbox import agent
from app.agents.inbox.entities import CONVERSATIONS, MESSAGES, Direction, now

MOST_PER_RUN = 300


async def _last_inbound(db, conv: dict) -> Optional[dict]:
    return await db[MESSAGES].find_one(
        {"workspace_id": conv["workspace_id"], "conversation_id": str(conv["_id"]),
         "direction": Direction.INBOUND.value},
        sort=[("received_at", -1)])


async def sweep(db, at=None, transport=None, process=None) -> int:
    """Answer the messages held until opening time whose business has since opened. Returns how many ran."""
    at = at or now()
    run = process or agent.process_inbound
    answered = 0
    convs = await db[CONVERSATIONS].find({"awaiting_open": True}).limit(MOST_PER_RUN).to_list(MOST_PER_RUN)
    for conv in convs:
        try:
            settings = await agent.load_settings(db, conv["workspace_id"])
            # Auto-replies turned off, or the business is still closed: leave the flag for a later run.
            if not settings["auto_reply_enabled"] or not agent.within_business_hours(settings["business_hours"], at):
                continue
            last = await _last_inbound(db, conv)
            # Claim it: unset the flag atomically, so a second worker never answers the same chat twice.
            claimed = await db[CONVERSATIONS].find_one_and_update(
                {"_id": conv["_id"], "awaiting_open": True}, {"$unset": {"awaiting_open": ""}})
            if not claimed or not last:
                continue
            # The normal reply pipeline: it re-decides from scratch (a person may have stepped in, the
            # window may have closed), and its per-message idempotency key stops any double answer.
            await run(db, conv["workspace_id"], str(conv["_id"]), str(last["_id"]), transport=transport)
            answered += 1
        except Exception as e:                      # one broken chat must never stop the sweep
            print(f"[Inbox] after-hours catch-up failed for {conv.get('_id')}: {type(e).__name__}: {e}", flush=True)
    if answered:
        print(f"🌅 Inbox: answered {answered} message(s) that were held until opening time", flush=True)
    return answered
