"""The channel account a conversation should be answered from."""
from __future__ import annotations

from typing import Optional

from bson import ObjectId

from app.core.primary_db import primary

from .entities import CHANNEL_ACCOUNTS, CONVERSATIONS


async def account_for(db, conv: Optional[dict]) -> Optional[dict]:
    """The account on the thread, or — when it was reconnected since the thread began, so
    its old record is gone — the workspace's current record for it, which the thread is then
    moved to. A customer who writes again after months still gets answered.

    Instagram and Facebook use the workspace's newest account on that platform. WhatsApp only
    ever uses the SAME number: a customer must not get a reply from a number they never wrote to."""
    if not conv:
        return None
    # A reply can follow a reconnect within seconds, before a replica has the new record.
    accounts = primary(db)[CHANNEL_ACCOUNTS]
    if ObjectId.is_valid(conv.get("channel_account_id", "")):
        found = await accounts.find_one({"_id": ObjectId(conv["channel_account_id"])})
        if found:
            return found
    query = {"workspace_id": conv.get("workspace_id"), "platform": conv.get("platform")}
    if conv.get("platform") == "whatsapp":
        if not conv.get("channel_external_id"):
            return None
        query["external_account_id"] = conv["channel_external_id"]
    elif conv.get("platform") not in ("instagram", "facebook"):
        return None
    found = await accounts.find_one(query, sort=[("connected_at", -1)])
    if found:
        await db[CONVERSATIONS].update_one({"_id": conv["_id"]}, {"$set": {"channel_account_id": str(found["_id"])}})
    return found


async def remember_numbers(db, rows: list[dict]) -> None:
    """Before a WhatsApp record is deleted, note its number on the threads that used it, so they
    can be answered again if the same number is reconnected."""
    for row in rows:
        if row.get("platform") != "whatsapp" or not row.get("external_account_id"):
            continue
        await db[CONVERSATIONS].update_many(
            {"workspace_id": row.get("workspace_id"), "channel_account_id": str(row["_id"])},
            {"$set": {"channel_external_id": str(row["external_account_id"])}})
