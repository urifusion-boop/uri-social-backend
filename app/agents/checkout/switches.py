"""What the shop has switched on for buying: the buttons in the chat, checkout as a whole, and each chat app. One small
record per business, so one read answers all of them. Paying on delivery was taken away (every payment goes through
Squad): `on_delivery` always reads false and can't be turned on."""
from __future__ import annotations

from typing import Any

from app.agents.catalog.models import utcnow
from app.agents.orders.models import OrderError

SETTINGS = "checkout_chat_settings"
CHANNELS = {"whatsapp": "WhatsApp", "instagram": "Instagram", "facebook": "Messenger"}
PAUSED, CHANNEL_OFF = "paused", "channel_off"


async def read(db, business_id: str) -> dict:
    row = await db[SETTINGS].find_one({"_id": business_id}) or {}
    return {"buttons": row.get("buttons", True), "paused": bool(row.get("paused")), "bag_reminder": bool(row.get("bag_reminder", True)),
            "channels_off": [c for c in row.get("channels_off") or [] if c in CHANNELS], "on_delivery": False,
            # Who pays Squad's and Uri's fees. Customers, unless the shop chose to take them from its own price.
            "fees_on_customer": row.get("fees_on_customer", True)}


def stopped(switches: dict, channel: str) -> str:
    """Why someone on this chat app can't place an order right now, or "" when they can."""
    if switches["paused"]:
        return PAUSED
    return CHANNEL_OFF if channel in switches["channels_off"] else ""


async def stopped_for(db, business_id: str, channel: str) -> str:
    return stopped(await read(db, business_id), channel)


async def save(db, business_id: str, body: Any, actor: str) -> None:
    """Only the switches sent change; one left out keeps what it had."""
    body, change = body if isinstance(body, dict) else {}, {}
    if body.get("on_delivery") is True:
        raise OrderError("Paying on delivery isn't available: customers pay online through Squad.", 422, "no_on_delivery")
    for key in ("buttons", "paused", "bag_reminder", "fees_on_customer"):
        if key in body:
            if not isinstance(body[key], bool):
                raise OrderError(f"{key} must be true or false.", 422, "bad_switch")
            change[key] = body[key]
    if "channels_off" in body:
        off = body["channels_off"]
        if not isinstance(off, list) or not all(isinstance(c, str) and c in CHANNELS for c in off):
            raise OrderError("Choose from WhatsApp, Instagram and Messenger.", 422, "bad_channel")
        change["channels_off"] = sorted(set(off))
    if change:
        await db[SETTINGS].update_one({"_id": business_id}, {"$set": {**change, "changed_by": actor, "changed_at": utcnow()}}, upsert=True)
