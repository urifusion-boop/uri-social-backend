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
# How many catalog items, at most, a customer's photo is compared with closely.
MATCH_CANDIDATES = 4
# How many of each item's photos are looked at in that close comparison (different angles, colours).
MATCH_PHOTOS_PER_ITEM = 3
# A bigger catalog is first narrowed by look: its main photos side by side on numbered sheets.
SHEET_TILES = 36            # 6 × 6 per sheet
SHEET_TILE_SIDE = 128
MAX_SHEETS = 3              # up to 108 items looked at; past that, the ones the words point at come first
THUMB_CACHE = "inbox_picture_thumbs"
# Photos the team sends from their own device.
TEAM_PHOTOS = "inbox_team_photos"
TEAM_PHOTO_MAX_BYTES = 10 * 1024 * 1024
# What a customer's photo mainly shows, as its description starts (media._DESCRIBE). Only a product
# photo is worth comparing with the catalog; a receipt or a document never is.
_NOT_PRODUCT = re.compile(r"^\s*\[(payment|receipt|document|other)\]", re.I)


def item_pictures(item: dict) -> list[str]:
    """The item's photos, main one first, as full links."""
    out = []
    for url in item.get("images") or []:
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            out.append(url)
    return out


def _image_label(item: dict, index: int) -> str:
    """The vendor's optional note on what a given photo shows ("silver", "back view"). Labels are
    aligned to images by position; a product may label some, all or none of its photos."""
    labels = item.get("image_labels")
    if isinstance(labels, dict):                       # {"0": "gold", "1": "silver"}
        return str(labels.get(str(index)) or labels.get(index) or "").strip()[:60]
    if isinstance(labels, (list, tuple)) and index < len(labels):
        return str(labels[index] or "").strip()[:60]
    return ""


def item_photo_entries(item: dict) -> list[dict]:
    """Every photo of the item, main first, each with the vendor's optional label. This is what lets
    Jane show all the designs and pick the colour or variation a customer actually asked for, instead
    of only ever sending the main shot."""
    entries = []
    for i, url in enumerate(item_pictures(item)):
        entries.append({"url": url, "label": _image_label(item, i)})
    return entries


def photo_source_note(item_id: str, entries: list[dict]) -> str:
    """How a catalog source tells Jane which photos it can send. One photo reads as before; several
    are listed with their ids and labels so Jane can send the colour/design asked for, or a few to
    compare. The first photo keeps the plain `catalog:<id>` id; the rest are `catalog:<id>#1`, `#2`…"""
    if not entries:
        return " Photo: none yet; there is no photo of this item to send."
    if len(entries) == 1:
        return " Photo: the business's photo of this item can be sent with your reply (show_pictures)."
    bits = []
    for i, e in enumerate(entries):
        pid = f"catalog:{item_id}" if i == 0 else f"catalog:{item_id}#{i}"
        what = e.get("label") or ("main" if i == 0 else f"view {i + 1}")
        bits.append(f"{pid} ({what})")
    return (f" Photos: {len(entries)} available of this item — send any by putting its id in show_pictures: "
            + "; ".join(bits)
            + ". When the customer asks to see the designs, colours or variations, or asks for a specific one "
              "(like a colour), send the photo(s) whose label matches what they asked for; if they want to "
              "compare or just say 'show me the options', send several. At most 3 photos in one reply.")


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
    """[{item_id, index}] or [{upload_id}] → the pictures to send: this business's own catalog photos,
    or photos its team uploaded in Onebox. A picture id from anywhere else, or an item without that
    photo, is dropped."""
    from app.agents.catalog.models import ITEMS
    out, seen = [], set()
    for p in (picks or [])[:MAX_PER_REPLY * 2]:
        if not isinstance(p, dict):
            continue
        upload_id = str(p.get("upload_id") or "")
        if upload_id:
            if ("upload", upload_id) in seen:
                continue
            seen.add(("upload", upload_id))
            up = await db[TEAM_PHOTOS].find_one({"_id": upload_id, "workspace_id": workspace_id})
            if up and str(up.get("url") or "").startswith("https://"):
                out.append({"item_id": "", "upload_id": upload_id, "name": up.get("name") or "Photo",
                            "url": up["url"], "caption": str(p.get("caption") or "")[:300]})
            if len(out) >= MAX_PER_REPLY:
                break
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
    from PIL import Image, ImageOps
    img = Image.open(io.BytesIO(data))
    img = ImageOps.exif_transpose(img)          # a phone photo the right way up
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


async def save_team_photo(db, workspace_id: str, conversation_id: str, data: bytes, name: str, actor_id: str) -> dict:
    """A photo someone on the team picked from their own device, kept as a JPEG every platform takes.
    Returns {upload_id, url, name}; raises ValueError when it isn't a usable picture."""
    if not data:
        raise ValueError("The photo is empty.")
    if len(data) > TEAM_PHOTO_MAX_BYTES:
        raise ValueError("That photo is over 10 MB. Pick a smaller one.")
    try:
        jpeg = await asyncio.get_running_loop().run_in_executor(None, _as_jpeg, data)
    except Exception:
        raise ValueError("That file isn't a photo we can send. Use a JPG, PNG or WEBP picture.")
    from app.utils.s3_upload import upload_bytes
    url = await upload_bytes(jpeg, folder=f"inbox-media/team-photos/{workspace_id}", resource_type="image")
    import uuid
    doc = {"_id": uuid.uuid4().hex, "workspace_id": workspace_id, "conversation_id": conversation_id,
           "url": url, "name": (name or "Photo")[:120], "actor_id": actor_id, "at": now()}
    await db[TEAM_PHOTOS].insert_one(doc)
    return {"upload_id": doc["_id"], "url": url, "name": doc["name"]}


# ── Sending ──────────────────────────────────────────────────────────────────

async def send_picture(conv: dict, account: dict, url: str, caption: str = "", buttons: Optional[list] = None) -> str:
    """Send one photo in a private chat. buttons: [(id, title)] under it, on WhatsApp. Returns the provider's message id; raises like meta_transport."""
    from .send import ProviderTimeout
    if not can_send_pictures(conv):
        raise Exception("photos can only be sent in private chats")
    if conv.get("platform") == Platform.WHATSAPP.value:
        from .whatsapp import _send
        if buttons and caption:
            from . import rich
            try:
                return await _send(account, {"to": conv.get("external_thread_id") or "", "type": "interactive",
                                             "interactive": rich.whatsapp_photo(url, caption, buttons)})
            except ProviderTimeout:
                raise
            except Exception as e:
                print(f"[Inbox] photo sent without its buttons: {str(e)[:200]}", flush=True)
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
    "A customer sent the FIRST photo to a shop in a chat. After it come items the shop sells, each with "
    "one or more of its own photos (different angles or colours of the same item). Is the customer's photo "
    "one of these items? Compare what the product is, its colour, shape, style and any visible text, not the "
    "background, lighting or who is wearing it. Answer JSON only: "
    '{"item": number of the best item or 0, "verdict": "same" (that exact product, in any of its photos) | '
    '"similar" (same kind of product, clearly different in colour, style or detail) | "none" (nothing like it), '
    '"why": short}'
)

_LOOK = (
    "A customer sent the FIRST photo to a shop. The next pictures are sheets of the shop's items, each tile "
    "numbered in its top-left corner. Which tiles show the same or a similar product as the customer's photo "
    "(what it is, colour, shape, style; ignore background and who is wearing it)? Answer JSON only: "
    '{"tiles": [up to 3 tile numbers, best first; [] if none look alike]}'
)


def _thumb_bytes(data: bytes, side: int) -> Optional[bytes]:
    try:
        from PIL import Image, ImageOps
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
        img.thumbnail((side, side))
        out = io.BytesIO()
        img.convert("RGB").save(out, "JPEG", quality=82)
        return out.getvalue()
    except Exception:
        return None


def _data_url(jpeg: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()


def _thumb(data: bytes, side: int) -> Optional[str]:
    small = _thumb_bytes(data, side)
    return _data_url(small) if small else None


async def _catalog_thumb(db, url: str, side: int) -> Optional[bytes]:
    """A small copy of one catalog photo, made once and kept, so comparing a customer's photo
    doesn't download the whole catalog every time."""
    hit = await db[THUMB_CACHE].find_one({"url": url, "side": side})
    if hit and hit.get("jpeg"):
        return bytes(hit["jpeg"])
    try:
        data, _ = await _download(url)
    except Exception:
        return None
    small = await asyncio.get_running_loop().run_in_executor(None, _thumb_bytes, data, side)
    if small:
        await db[THUMB_CACHE].update_one({"url": url, "side": side},
                                         {"$set": {"jpeg": small, "at": now()}}, upsert=True)
    return small


def _sheet(tiles: list[tuple[int, bytes]]) -> Optional[str]:
    """Numbered tiles side by side, 6 to a row: one picture for the first, quick look."""
    try:
        from PIL import Image, ImageDraw
        cols, side = 6, SHEET_TILE_SIDE
        rows = (len(tiles) + cols - 1) // cols
        sheet = Image.new("RGB", (cols * side, rows * side), (255, 255, 255))
        draw = ImageDraw.Draw(sheet)
        for k, (number, jpeg) in enumerate(tiles):
            img = Image.open(io.BytesIO(jpeg)).convert("RGB")
            img.thumbnail((side - 4, side - 4))
            x, y = (k % cols) * side, (k // cols) * side
            sheet.paste(img, (x + (side - img.width) // 2, y + (side - img.height) // 2))
            draw.rectangle([x, y, x + 26, y + 16], fill=(0, 0, 0))
            draw.text((x + 3, y + 2), str(number), fill=(255, 255, 0))
            draw.rectangle([x, y, x + side - 1, y + side - 1], outline=(200, 200, 200))
        out = io.BytesIO()
        sheet.save(out, "JPEG", quality=85)
        return _data_url(out.getvalue())
    except Exception:
        return None


async def _vision_json(content: list[dict], max_tokens: int = 300) -> dict:
    import openai
    from app.core.config import settings
    from .llm import request_args
    model = settings.INBOX_CLASSIFY_MODEL      # the same small model that describes customer photos
    client = openai.AsyncOpenAI(api_key=settings.openai_key_for("onebox"))
    resp = await client.chat.completions.create(
        model=model, messages=[{"role": "user", "content": content}],
        response_format={"type": "json_object"}, timeout=40, **request_args(model, max_tokens, reasoning_effort="low"))
    try:
        return json.loads(resp.choices[0].message.content or "{}")
    except ValueError:
        return {}


async def _ask_look(customer: str, sheets: list[str]) -> dict:
    content: list[dict] = [{"type": "text", "text": _LOOK},
                           {"type": "image_url", "image_url": {"url": customer, "detail": "low"}}]
    for sheet in sheets:
        content.append({"type": "image_url", "image_url": {"url": sheet, "detail": "high"}})
    return await _vision_json(content, 120)


async def _ask_vision(customer: str, theirs: list[tuple[dict, list[str]]]) -> dict:
    content: list[dict] = [{"type": "text", "text": _MATCH},
                           {"type": "image_url", "image_url": {"url": customer, "detail": "low"}}]
    for n, (item, pics) in enumerate(theirs, 1):
        content.append({"type": "text", "text": f"Item {n}: {item['name']}"})
        for pic in pics:
            content.append({"type": "image_url", "image_url": {"url": pic, "detail": "low"}})
    return await _vision_json(content, 300)


def worth_matching(description: str) -> bool:
    """False for a photo that clearly isn't of a product: a payment receipt, a document, a selfie."""
    return not _NOT_PRODUCT.match(description or "")


async def _candidates(db, workspace_id: str, description: str, customer: str, look=None) -> list[dict]:
    """The few catalog items worth a close look: every item when there are only a few, else the ones
    that LOOK like the customer's photo on the sheets, then the ones its description names."""
    from app.agents.catalog.ai_tools import search
    from app.agents.catalog.models import ITEMS
    rows = [i for i in await db[ITEMS].find({"business_id": workspace_id, "status": "active"})
            .sort("updated_at", -1).to_list(2000) if item_pictures(i)]
    if len(rows) <= MATCH_CANDIDATES:
        return rows
    named = [i for i in await search(db, workspace_id, description, limit=8) if item_pictures(i)] if description else []
    named_ids = {str(i["_id"]) for i in named}
    ordered = named + [i for i in rows if str(i["_id"]) not in named_ids]
    ordered = ordered[:SHEET_TILES * MAX_SHEETS]

    by_look: list[dict] = []
    tiles: list[tuple[int, bytes, dict]] = []
    for number, item in enumerate(ordered, 1):
        small = await _catalog_thumb(db, item_pictures(item)[0], SHEET_TILE_SIDE)
        if small:
            tiles.append((number, small, item))
    sheets = []
    for k in range(0, len(tiles), SHEET_TILES):
        sheet = _sheet([(n, b) for n, b, _ in tiles[k:k + SHEET_TILES]])
        if sheet:
            sheets.append(sheet)
    if sheets:
        try:
            answer = await (look or _ask_look)(customer, sheets)
            numbers = {n: item for n, _, item in tiles}
            for t in (answer.get("tiles") or [])[:3]:
                try:
                    item = numbers.get(int(t))
                except (TypeError, ValueError):
                    item = None
                if item is not None and item not in by_look:
                    by_look.append(item)
        except Exception as e:      # the words alone still narrow it
            print(f"[InboxPictures] look pass failed: {e}", flush=True)

    out: list[dict] = []
    for item in by_look + named:
        if str(item["_id"]) not in {str(o["_id"]) for o in out}:
            out.append(item)
    return out[:MATCH_CANDIDATES]


async def match_photo(db, workspace_id: str, data: bytes, description: str, ask=None, look=None) -> Optional[dict]:
    """The catalog item a customer's photo shows: {item_id, name, verdict: same|similar|none}, or None
    when there is nothing to compare (no catalog photos, or the photo is a receipt or document).
    ask / look: the two vision steps, replaced in tests."""
    if not worth_matching(description):
        return None
    customer = _thumb(data, 768)
    if not customer:
        return None
    candidates = await _candidates(db, workspace_id, description or "", customer, look)
    if not candidates:
        return None
    theirs: list[tuple[dict, list[str]]] = []
    for item in candidates:
        pics = []
        for url in item_pictures(item)[:MATCH_PHOTOS_PER_ITEM]:
            small = await _catalog_thumb(db, url, 384)
            if small:
                pics.append(_data_url(small))
        if pics:
            theirs.append((item, pics))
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
