"""Business details Jane needs before customers ask (payments, delivery, returns, where to find the
business), the "Get Jane ready" checklist, and what customers asked that wasn't set up yet.

From a real chat on 17 Dec 2026: a customer ready to pay N90,000 asked "Where can I pay?" and "Send the
account number", and was told twice to "message the team", on the business's own number. There was
nowhere to put payment details, and nothing told the owner they were missing."""
import re
from datetime import timedelta
from typing import Any, Optional

from .entities import CHANNEL_ACCOUNTS, now

DETAILS = "inbox_business_details"
ASKS = "inbox_setup_asks"
ASKS_WINDOW = timedelta(days=7)

# section -> field -> (label, max length)
FIELDS: dict[str, dict[str, tuple[str, int]]] = {
    "payments": {"bank_name": ("Bank", 80), "account_name": ("Account name", 120),
                 "account_number": ("Account number", 40), "payment_link": ("Payment link", 400),
                 "note": ("Note for customers", 400)},
    "delivery": {"areas": ("Areas delivered to", 400), "fees": ("Delivery fees", 400),
                 "time": ("How long delivery takes", 200), "pickup": ("Pickup address and times", 400)},
    "orders": {"how": ("How orders are confirmed", 400), "deposit": ("Deposit", 200),
               "minimum": ("Minimum order", 200)},
    "returns": {"policy": ("Returns and refunds", 600)},
    "contact": {"address": ("Address", 300), "landmark": ("How to find us", 300),
                "social": ("Instagram, website or other pages", 300)},
}
TITLES = {"payments": "Payments", "delivery": "Delivery & pickup", "orders": "Orders",
          "returns": "Returns & refunds", "contact": "Location & contact"}
# What a section needs before it counts as set up.
_NEEDS = {"payments": lambda s: bool(s.get("account_number") or s.get("payment_link")),
          "delivery": lambda s: bool(s.get("areas") or s.get("fees") or s.get("pickup")),
          "orders": lambda s: any(s.values()),
          "returns": lambda s: bool(s.get("policy")),
          "contact": lambda s: bool(s.get("address") or s.get("social"))}

# What a customer asks that a section answers. Plain words, Nigerian English and Pidgin included.
_ASKS = {
    "payments": r"\b(how (do|can|will) i pay|where (do|can|will|should) i pay|where to pay|how to pay|pay(ment)? (details|info|method|option)s?|"
                r"account (number|no|details|name)|acct|acc(t)? ?no|bank (details|account)|which bank|send (me )?(the|your) (account|acct|bank)|"
                r"transfer (to|details)|how i (go|fit) pay|wetin be (the|your) account|payment link|i want to pay|ready to pay|i('m| am) paying)\b",
    "delivery": r"\b(deliver(y|ies)?|ship(ping)?|dispatch|waybill|how long (will|does) it take|when will (it|i) (get|arrive|come)|"
                r"pick ?up|delivery fee|do you deliver|send (it )?to)\b",
    "returns": r"\b(return(s|ed)?|refund(s|ed)?|exchange|money back|swap it|change it)\b",
    "contact": r"\b(where (are|is) (you|your (shop|store|office))|your (address|location)|where (do|can) i (find|see) you|"
                r"which (area|place) are you|where you dey|location)\b",
}


def _clean(section: str, raw: Any) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    out = {}
    for key, (_, limit) in FIELDS[section].items():
        value = re.sub(r"[ \t]+", " ", str(raw.get(key) or "")).strip()[:limit]
        if key == "payment_link" and value and not re.match(r"^https?://", value, re.I):
            value = "https://" + value
        if key == "account_number":
            value = re.sub(r"[^0-9A-Za-z \-]", "", value).strip()
        out[key] = value
    return out


async def load(db, workspace_id: str) -> dict:
    doc = await db[DETAILS].find_one({"workspace_id": workspace_id}) or {}
    return {section: _clean(section, doc.get(section)) for section in FIELDS}


async def save(db, workspace_id: str, raw: dict, actor_id: str = "") -> dict:
    """Saves the sections sent; a section left out keeps what it had."""
    current = await load(db, workspace_id)
    for section in FIELDS:
        if isinstance((raw or {}).get(section), dict):
            current[section] = _clean(section, {**current[section], **raw[section]})
    await db[DETAILS].update_one({"workspace_id": workspace_id},
                                 {"$set": {**current, "updated_at": now(), "updated_by": actor_id}},
                                 upsert=True)
    return current


def is_set(details: dict, section: str) -> bool:
    return _NEEDS[section](details.get(section) or {})


def sources(details: dict, business: str = "") -> list[dict]:
    """The details as facts Jane may quote, word for word for the numbers."""
    who = business or "the business"
    out = []
    p = details.get("payments") or {}
    if is_set(details, "payments"):
        parts = []
        if p.get("account_number"):
            parts.append("bank transfer to " + ", ".join(x for x in (
                p.get("bank_name") and f"{p['bank_name']}",
                p.get("account_name") and f"account name {p['account_name']}",
                f"account number {p['account_number']}") if x))
        if p.get("payment_link"):
            parts.append(f"pay online at {p['payment_link']}")
        text = f"How to pay {who}: " + "; or ".join(parts) + "."
        if p.get("note"):
            text += " " + p["note"]
        out.append({"id": "business:payments", "label": "Business details · Payments", "text": text,
                    "approved": True, "price_or_stock": False})
    for section in ("delivery", "orders", "returns", "contact"):
        values = details.get(section) or {}
        lines = [f"{FIELDS[section][k][0]}: {v}" for k, v in values.items() if v]
        if lines:
            out.append({"id": f"business:{section}", "label": f"Business details · {TITLES[section]}",
                        "text": f"{TITLES[section]} at {who}. " + " ".join(lines),
                        "approved": True, "price_or_stock": section in ("delivery", "orders")})
    return out


def asked_about(text: str) -> list[str]:
    """The sections a customer's message asks about."""
    low = (text or "").lower()
    return [s for s, rule in _ASKS.items() if re.search(rule, low)]


def wants_to_pay(text: str) -> bool:
    return "payments" in asked_about(text)


async def note_asks(db, workspace_id: str, conversation_id: str, text: str, details: dict) -> list[str]:
    """Remember the questions this message asked that the owner hasn't set up an answer for."""
    missing = [s for s in asked_about(text) if not is_set(details, s)]
    for section in missing:
        await db[ASKS].update_one(
            {"workspace_id": workspace_id, "section": section, "conversation_id": conversation_id},
            {"$set": {"at": now()}}, upsert=True)
    return missing


async def recent_asks(db, workspace_id: str) -> dict[str, int]:
    """How many chats asked about each missing section this week."""
    since = now() - ASKS_WINDOW
    counts: dict[str, int] = {}
    async for row in db[ASKS].find({"workspace_id": workspace_id, "at": {"$gte": since}}):
        counts[row["section"]] = counts.get(row["section"], 0) + 1
    return counts


async def checklist(db, workspace_id: str) -> dict:
    """Everything Jane needs, what's done, and what customers asked for that isn't set up."""
    from app.agents.catalog.models import ITEMS
    from .agent import SETTINGS, load_settings
    from .voice import PROFILES

    details = await load(db, workspace_id)
    asks = await recent_asks(db, workspace_id)
    # A section the owner has since filled in no longer needs a nudge.
    asks = {s: n for s, n in asks.items() if not is_set(details, s)}
    settings = await load_settings(db, workspace_id)
    stored = await db[SETTINGS].find_one({"workspace_id": workspace_id}, {"business_hours": 1}) or {}
    channels = await db[CHANNEL_ACCOUNTS].count_documents({"workspace_id": workspace_id})
    products = await db[ITEMS].count_documents({"business_id": workspace_id, "status": "active"})
    with_photo = await db[ITEMS].count_documents({"business_id": workspace_id, "status": "active",
                                                  "images.0": {"$exists": True}})
    voice = await db[PROFILES].count_documents({"workspace_id": workspace_id, "status": "published"})

    def item(key, title, done, why, important=False, detail="", where=""):
        return {"key": key, "title": title, "done": bool(done), "why": why, "important": important,
                "detail": detail, "where": where or key, "asked": asks.get(key, 0)}

    items = [
        item("channels", "Connect WhatsApp, Instagram or Facebook", channels,
             "So customer messages reach Onebox.", important=True),
        item("products", "Add your products or services", products,
             "Jane quotes prices and sends photos from here.", important=True,
             detail=(f"{products - with_photo} without a photo" if products and with_photo < products else "")),
        item("payments", "Add your payment details", is_set(details, "payments"),
             "So Jane can tell a customer how to pay the moment they're ready.", important=True),
        item("delivery", "Delivery and pickup", is_set(details, "delivery"),
             "Areas, fees and how long it takes."),
        item("returns", "Returns and refunds", is_set(details, "returns"),
             "What you do if a customer isn't happy."),
        item("contact", "Your location", is_set(details, "contact"),
             "Where customers can find you."),
        item("hours", "Business hours", bool(stored.get("business_hours")),
             "Outside these hours Jane leaves messages for you."),
        item("voice", "Jane's Brand Voice", voice, "How Jane sounds when she writes."),
        item("auto_reply", "Turn on Jane's replies", settings.get("auto_reply_enabled"),
             "Until then Jane only writes drafts for you."),
    ]
    done = sum(1 for i in items if i["done"])
    return {"items": items, "done": done, "total": len(items),
            "important_missing": [i["key"] for i in items if i["important"] and not i["done"]],
            "asked": [{"section": s, "title": TITLES.get(s, s), "chats": n} for s, n in
                      sorted(asks.items(), key=lambda kv: -kv[1])]}
