"""Where a customer's later order updates go, when the chat they bought in can't carry them.

Instagram only lets a business write for a day after the customer's last message, and Messenger's own way round
that isn't set up. So a buyer there picks, on the order page, where updates go once the chat has gone quiet: the
shop's WhatsApp number (the approved order messages, to the phone they gave) or email. On Messenger they may also
keep them in the chat. Text messages are not offered: there is no provider yet. WhatsApp buyers aren't asked; their
chat already carries the approved messages."""
from __future__ import annotations

from typing import Any, Optional

from app.agents.catalog.models import utcnow

CHAT, WHATSAPP, EMAIL = "chat", "whatsapp", "email"


async def _shop_whatsapp(db, business_id: str) -> Optional[dict]:
    from app.agents.inbox.entities import CHANNEL_ACCOUNTS
    return await db[CHANNEL_ACCOUNTS].find_one({"workspace_id": business_id, "platform": "whatsapp"}, sort=[("_id", -1)])


async def choices(db, order: dict) -> Optional[dict]:
    """{"options", "default"} for the order page, or None when the customer isn't asked."""
    channel = ((order.get("customer") or {}).get("channel") or "").lower()
    if channel not in ("instagram", "facebook", "messenger"):
        return None
    wa = await _shop_whatsapp(db, order["business_id"]) is not None
    options = ([CHAT] if channel != "instagram" else []) + ([WHATSAPP] if wa else []) + [EMAIL]
    if len(options) < 2:            # nothing to choose: updates go by email when there is one, as before
        return None
    return {"options": options, "default": options[0], "channel": "messenger" if channel != "instagram" else "instagram"}


def check(raw: Any, offered: Optional[dict], email: str) -> tuple[str, dict]:
    """(the choice, problems by field) from what the order page sent."""
    if not offered:
        return "", {}
    choice = raw if raw in offered["options"] else offered["default"]
    if choice == EMAIL and not email:
        return choice, {"email": "Enter your email so we can send your updates"}
    return choice, {}


async def by_whatsapp_number(db, order: dict, key: str, amount: str, dedupe: str, sender=None) -> Optional[dict]:
    """The approved message from the shop's WhatsApp number to the phone the customer gave. It lands in a WhatsApp chat
    in Onebox, so their reply is seen there. None when there's nothing approved, or no number to send it to."""
    from app.agents.inbox import labels
    from app.agents.inbox.entities import CONVERSATIONS, IDENTITIES
    from . import updates
    to = labels.phone((order.get("customer") or {}).get("phone"))
    account = await _shop_whatsapp(db, order["business_id"])
    if not to or not account or not key:
        return None
    ws = order["business_id"]
    who = await db[IDENTITIES].find_one_and_update(
        {"workspace_id": ws, "platform": "whatsapp", "external_user_id": to},
        {"$setOnInsert": {"workspace_id": ws, "platform": "whatsapp", "external_user_id": to, "first_seen_at": utcnow()},
         "$set": {"display_name": order["customer"].get("name") or f"+{to}"}}, upsert=True, return_document=True)
    key_ = {"workspace_id": ws, "platform": "whatsapp", "kind": "dm", "external_thread_id": to}
    insert = {**key_, "contact_identity_id": str(who["_id"]), "status": "open", "assignee_id": "", "tags": [],
              "display_name": order["customer"].get("name") or f"+{to}", "created_at": utcnow(), "started_for_order": order["_id"]}
    conv = await db[CONVERSATIONS].find_one_and_update(
        key_, {"$setOnInsert": insert, "$set": {"channel_account_id": str(account["_id"])}}, upsert=True, return_document=True)
    return await updates.by_whatsapp(db, order, conv, account, key, amount, dedupe, sender=sender)
