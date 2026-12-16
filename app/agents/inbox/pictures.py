"""Product pictures in Onebox chats: sending the catalog's photos, and recognising a customer's photo.

The catalog is the one place pictures live. The business adds them to an item (Catalog → item →
Photos, the first one is the main photo), and from then on:

· Jane sends them. When a customer asks to see something, or asks "do you have this?" about an item
  in stock, her reply names the catalog items to show and their main photos go after the reply. Only
  catalog photos are ever sent: never a picture found elsewhere, never one the model describes.
· The team sends them too, from the reply box (Product photo), picking from the same catalog.
· A photo a customer sends is compared with the catalog's photos. Its written description (media.py)
  finds the likely items, and a vision model looks at the customer's photo next to theirs and says
  whether it is the same product, a similar one, or nothing they sell. Jane reads that as part of the
  message, so "do you have this?" gets "Yes, that's our Ginger Bone Straight" with the business's own photo.

WhatsApp only takes JPEG or PNG photos up to 5 MB, and Instagram and Messenger need a link they can
fetch, so a catalog photo in another format (WEBP) or too large is converted once into a JPEG copy in
the media bucket and the copy is reused after that.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import re
from typing import Any, Optional

import httpx

from .entities import Kind, Platform, now

MAX_PER_REPLY = 3
PICTURE_CACHE = "inbox_picture_copies"
_OK_TYPES = ("image/jpeg", "image/png")
_MAX_BYTES = 5 * 1024 * 1024
_MAX_SIDE = 1600
TIMEOUT = httpx.Timeout(20.0)
# How many catalog items, at most, a customer's photo is compared with in one look.
MATCH_CANDIDATES = 4
# A business this small is compared in full when the photo's description names none of its items.
SMALL_CATALOG = 12


def item_pictures(item: dict) -> list[str]:
    """The item's photos, main one first, as full links."""
    out = []
    for url in item.get("images") or []:
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            out.append(url)
    return out


def caption_for(item: dict) -> str:
    """"Ginger Bone Straight · ₦75,000": what the business would write under the photo."""
    from app.agents.catalog.ai_tools import money
    from app.agents.catalog.items import effective_price
    price, currency = effective_price(item)
    return f"{item['name']} · {money(price, currency)}" if price is not None else item["name"]


def can_send_pictures(conv: dict) -> bool:
    """Private chats on WhatsApp, Instagram and Messenger. A public comment can't carry a photo."""
    return conv.get("kind", Kind.DM.value) == Kind.DM.value


async def items_with_pictures(db, workspace_id: str, query: str = "", limit: int = 30) -> list[dict]:
    """Active catalog items that have photos, for the reply box's picker: the ones the words point at
    first, else all of them by name."""
    from app.agents.catalog.ai_tools import search
    from app.agents.catalog.models import ITEMS
    if query.strip():
        found = [i for i in await search(db, workspace_id, query, limit=limit) if item_pictures(i)]
        if found:
            return found
        words = query.strip().lower()
        rows = await db[ITEMS].find({"business_id": workspace_id, "status": "active"}).to_list(800)
        return [i for i in rows if item_pictures(i) and words in (i["name"] + " " + (i.get("category") or "")).lower()][:limit]
    rows = await db[ITEMS].find({"business_id": workspace_id, "status": "active"}).sort("name", 1).to_list(800)
    return [i for i in rows if item_pictures(i)][:limit]


async def resolve(db, workspace_id: str, picks: list[dict]) -> list[dict]:
    """[{item_id, index}] → the pictures to send, from this business's own catalog only.
    A picture id from anywhere else, or an item without that photo, is dropped."""
    from app.agents.catalog.models import ITEMS
    out, seen = [], set()
    for p in (picks or [])[:MAX_PER_REPLY * 2]:
        if not isinstance(p, dict):
            continue
        item_id = str(p.get("item_id") or "")
        try:
            index = max(0, int(p.get("index") or 0))
        except (TypeError, ValueError):
            index = 0
        if (item_id, index) in seen:
            continue
        seen.add((item_id, index))
        item = await db[ITEMS].find_one({"_id": item_id, "business_id": workspace_id, "status": "active"})
        photos = item_pictures(item or {})
        if not item or index >= len(photos):
            continue
        out.append({"item_id": str(item["_id"]), "name": item["name"], "url": photos[index],
                    "caption": caption_for(item)})
        if len(out) >= MAX_PER_REPLY:
            break
    return out


# ── Getting a photo into a form every platform accepts ───────────────────────

async def _download(url: str) -> tuple[bytes, str]:
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True) as client:
        r = await client.get(url)
        r.raise_for_status()
        return r.content, (r.headers.get("content-type") or "").split(";")[0].strip().lower()


def _as_jpeg(data: bytes) -> bytes:
    from PIL import Image
    img = Image.open(io.BytesIO(data))
    img.thumbnail((_MAX_SIDE, _MAX_SIDE))
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        back = Image.new("RGB", img.size, (255, 255, 255))
        back.paste(img, mask=img.split()[-1])
        img = back
    out = io.BytesIO()
    img.convert("RGB").save(out, "JPEG", quality=88)
    return out.getvalue()


async def sendable_url(db, url: str) -> str:
    """A link to this photo that WhatsApp, Instagram and Messenger all accept: the original when it is
    already a JPEG or PNG under 5 MB, else a JPEG copy, made once and reused."""
    cached = await db[PICTURE_CACHE].find_one({"source": url})
    if cached:
        return cached["url"]
    data, mime = await _download(url)
    if mime in _OK_TYPES and len(data) <= _MAX_BYTES:
        return url
    copy = await asyncio.get_running_loop().run_in_executor(None, _as_jpeg, data)
    from app.utils.s3_upload import upload_bytes
    link = await upload_bytes(copy, folder="inbox-media/catalog-pictures", resource_type="image")
    await db[PICTURE_CACHE].update_one({"source": url}, {"$set": {"url": link, "at": now()}}, upsert=True)
    return link


# ── Sending ──────────────────────────────────────────────────────────────────

async def send_picture(conv: dict, account: dict, url: str, caption: str = "") -> str:
    """Send one photo in a private chat. Returns the provider's message id; raises like meta_transport."""
    from .send import ProviderTimeout
    if not can_send_pictures(conv):
        raise Exception("photos can only be sent in private chats")
    if conv.get("platform") == Platform.WHATSAPP.value:
        from .whatsapp import _send
        image: dict[str, Any] = {"link": url}
        if caption:
            image["caption"] = caption[:1024]
        return await _send(account, {"to": conv.get("external_thread_id") or "", "type": "image", "image": image})

    from .meta_transport import _graph_base
    token = account.get("access_token") or ""
    page_id = account.get("page_id") or account.get("external_account_id") or ""
    recipient = conv.get("external_thread_id") or ""
    if not (token and page_id and recipient):
        raise Exception("missing page id, token or recipient for a direct message")
    payload = {"recipient": {"id": recipient},
               "message": {"attachment": {"type": "image", "payload": {"url": url, "is_reusable": True}}},
               "messaging_type": "RESPONSE", "access_token": token}
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            r = await client.post(f"{_graph_base()}/{page_id}/messages", json=payload)
    except (httpx.TimeoutException, httpx.TransportError) as e:
        raise ProviderTimeout(str(e)) from e
    if r.status_code >= 400:
        try:
            detail = (r.json().get("error") or {}).get("message", "")
        except ValueError:
            detail = r.text[:200]
        raise Exception(f"Meta rejected the photo: {detail or r.status_code}")
    body = r.json()
    return body.get("message_id") or body.get("id") or ""


# ── Recognising a customer's photo ───────────────────────────────────────────

_MATCH = (
    "A customer sent the FIRST photo to a shop in a chat. The other photos are items the shop sells, "
    "numbered in order. Is the customer's photo one of them? Compare what the product is, its colour, "
    "shape, style and any visible text, not the background or lighting. Answer JSON only: "
    '{"item": number of the best item or 0, "verdict": "same" (that exact product) | "similar" (same kind '
    'of product, clearly different in colour, style or detail) | "none" (nothing like it), "why": short}'
)


def _thumb(data: bytes, side: int) -> Optional[str]:
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(data))
        img.thumbnail((side, side))
        out = io.BytesIO()
        img.convert("RGB").save(out, "JPEG", quality=82)
        return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()
    except Exception:
        return None


async def _candidates(db, workspace_id: str, description: str) -> list[dict]:
    from app.agents.catalog.ai_tools import search
    from app.agents.catalog.models import ITEMS
    found = [i for i in await search(db, workspace_id, description, limit=8) if item_pictures(i)]
    if found:
        return found[:MATCH_CANDIDATES]
    rows = [i for i in await db[ITEMS].find({"business_id": workspace_id, "status": "active"}).to_list(200)
            if item_pictures(i)]
    return rows if len(rows) <= SMALL_CATALOG else []


async def _ask_vision(customer: str, theirs: list[tuple[dict, str]]) -> dict:
    import openai
    from app.core.config import settings
    from .llm import request_args
    model = settings.INBOX_CLASSIFY_MODEL      # the same small model that describes customer photos
    content: list[dict] = [{"type": "text", "text": _MATCH},
                           {"type": "image_url", "image_url": {"url": customer, "detail": "low"}}]
    for n, (item, pic) in enumerate(theirs, 1):
        content += [{"type": "text", "text": f"Item {n}: {item['name']}"},
                    {"type": "image_url", "image_url": {"url": pic, "detail": "low"}}]
    client = openai.AsyncOpenAI(api_key=settings.jane_ads_openai_key)
    resp = await client.chat.completions.create(
        model=model, messages=[{"role": "user", "content": content}],
        response_format={"type": "json_object"}, timeout=40, **request_args(model, 300, reasoning_effort="low"))
    try:
        return json.loads(resp.choices[0].message.content or "{}")
    except ValueError:
        return {}


async def match_photo(db, workspace_id: str, data: bytes, description: str, ask=None) -> Optional[dict]:
    """The catalog item a customer's photo shows: {item_id, name, verdict: same|similar|none}, or None
    when the business has no photos to compare with (nothing is said then). ask: the vision step,
    replaced in tests."""
    candidates = await _candidates(db, workspace_id, description or "")
    if not candidates:
        return None
    customer = _thumb(data, 768)
    if not customer:
        return None
    theirs = []
    for item in candidates:
        try:
            pic, _ = await _download(item_pictures(item)[0])
        except Exception:
            continue
        thumb = _thumb(pic, 512)
        if thumb:
            theirs.append((item, thumb))
    if not theirs:
        return None
    answer = await (ask or _ask_vision)(customer, theirs)
    verdict = str(answer.get("verdict") or "").lower()
    try:
        n = int(answer.get("item") or 0)
    except (TypeError, ValueError):
        n = 0
    if verdict not in ("same", "similar") or not 1 <= n <= len(theirs):
        return {"item_id": "", "name": "", "verdict": "none"}
    item = theirs[n - 1][0]
    return {"item_id": str(item["_id"]), "name": item["name"], "verdict": verdict}


def match_line(match: Optional[dict]) -> str:
    """What Jane reads about the match, next to the photo's description."""
    if not match:
        return ""
    if match.get("verdict") == "same":
        return f'[That photo is the catalog item "{match["name"]}": the same product.]'
    if match.get("verdict") == "similar":
        return (f'[That photo is not exactly anything in the catalog. The closest catalog item is "{match["name"]}", '
                "a similar product: say it is similar, not the same.]")
    return "[Nothing in the catalog looks like that photo: the business doesn't list it.]"


# ── Links to the chat the customer is already in ─────────────────────────────

_SAME_CHANNEL = {
    Platform.WHATSAPP.value: re.compile(r"(wa\.me/|api\.whatsapp\.com/|whatsapp\.com/(send|message|catalog))", re.I),
    Platform.FACEBOOK.value: re.compile(r"(m\.me/|messenger\.com/)", re.I),
    Platform.INSTAGRAM.value: re.compile(r"(ig\.me/)", re.I),
}


def same_channel_link(platform: str, text: str) -> bool:
    """A link that only opens a chat on the platform the customer is already chatting on."""
    rule = _SAME_CHANNEL.get(platform or "")
    return bool(rule and rule.search(text or ""))
