"""Photos, videos, voice notes and documents customers send to the inbox.

Meta only hands us a reference: a WhatsApp media id (downloadable with the business's
token, for a limited time) or an Instagram/Messenger CDN link that expires. So each file
is fetched as soon as the message is stored and kept in our own S3 bucket under an
unguessable key; the inbox shows it through short-lived signed links.

Jane can't take a picture into every step of her reply, so each photo is described once,
on arrival, by a vision model. The description is stored on the attachment and read into
the conversation as text (see agent._history), which also lets the catalog lookup find
the product a customer photographed.
"""
from __future__ import annotations

import asyncio
import base64
import io
import mimetypes
import os
import re
import uuid
from functools import partial
from typing import Optional

import httpx

from .entities import MESSAGES, now

MAX_BYTES = 25 * 1024 * 1024          # larger files are noted, not stored
LINK_SECONDS = 3600
TIMEOUT = httpx.Timeout(30.0)
FOLDER = "inbox-media"

# Instagram/Messenger attachment types → ours. Shares, reels and story mentions are links
# to Instagram content, not files the customer sent, so they're left as they are.
_META_KINDS = {"image": "image", "video": "video", "audio": "audio", "file": "document", "sticker": "sticker"}
_KINDS = {"image", "video", "audio", "document", "sticker"}


def _bucket() -> str:
    return os.environ.get("S3_MEDIA_BUCKET", "")


def _s3():
    from app.utils import s3_upload
    return s3_upload


def _ext(mime: str, filename: str = "") -> str:
    if filename and "." in filename:
        ext = filename.rsplit(".", 1)[-1].lower()
        if re.fullmatch(r"[a-z0-9]{1,8}", ext):
            return "." + ext
    mime = (mime or "").split(";")[0].strip()
    return {"image/jpeg": ".jpg", "audio/ogg": ".ogg", "audio/mpeg": ".mp3"}.get(mime) \
        or mimetypes.guess_extension(mime) or ""


def _safe_name(filename: str) -> str:
    return re.sub(r"[^\w.\- ]", "_", filename or "")[:120].strip() or "file"


async def _download(client: httpx.AsyncClient, url: str, headers: Optional[dict] = None) -> tuple[bytes, str]:
    """The file, refusing anything over MAX_BYTES without reading it all."""
    async with client.stream("GET", url, headers=headers or {}, follow_redirects=True) as r:
        r.raise_for_status()
        if int(r.headers.get("content-length") or 0) > MAX_BYTES:
            raise ValueError("too_large")
        chunks, size = [], 0
        async for chunk in r.aiter_bytes():
            size += len(chunk)
            if size > MAX_BYTES:
                raise ValueError("too_large")
            chunks.append(chunk)
        return b"".join(chunks), r.headers.get("content-type", "")


async def _fetch(client: httpx.AsyncClient, platform: str, att: dict, token: str) -> tuple[bytes, str]:
    if platform == "whatsapp":
        from .whatsapp import _graph
        # The media id → a short-lived download link, which also needs the token.
        meta = (await client.get(f"{_graph()}/{att['media_id']}",
                                 params={"access_token": token})).json()
        if not meta.get("url"):
            raise ValueError((meta.get("error") or {}).get("message") or "no download link from Meta")
        if int(meta.get("file_size") or 0) > MAX_BYTES:
            raise ValueError("too_large")
        data, ctype = await _download(client, meta["url"], {"Authorization": f"Bearer {token}"})
        return data, meta.get("mime_type") or ctype
    url = (att.get("payload") or {}).get("url") or att.get("url") or ""
    if not url:
        raise ValueError("no link to the file")
    return await _download(client, url)


async def _put(key: str, data: bytes, mime: str, filename: str, kind: str) -> None:
    s3 = _s3()
    extra = {"ContentType": mime or "application/octet-stream"}
    if kind == "document":
        extra["ContentDisposition"] = f'attachment; filename="{_safe_name(filename)}"'
    await asyncio.get_event_loop().run_in_executor(
        None, partial(s3._s3_client.put_object, Bucket=_bucket(), Key=key, Body=data, **extra))


def signed_url(att: dict) -> str:
    """A link the inbox can show for an hour, or "" when the file isn't stored."""
    if not (att.get("key") and _bucket()):
        return ""
    try:
        return _s3()._s3_presign_client.generate_presigned_url(
            "get_object", Params={"Bucket": _bucket(), "Key": att["key"]}, ExpiresIn=LINK_SECONDS)
    except Exception as e:
        print(f"[InboxMedia] couldn't sign {att.get('key')}: {e}", flush=True)
        return ""


def for_display(att: dict, recent: bool = True) -> dict:
    """What the inbox needs about one attachment: never the S3 key or Meta's ids. A file not
    kept yet is "pending" only on a message that just arrived; on older ones (including
    messages from before files were kept) it is "unavailable"."""
    kind = att.get("type") or ""
    return {
        "type": _META_KINDS.get(kind, kind),
        "mime_type": att.get("mime_type") or "",
        "filename": att.get("filename") or "",
        "size": att.get("size") or 0,
        "url": signed_url(att),
        "status": att.get("status") or ("stored" if att.get("key") else "pending" if recent else "unavailable"),
        "description": att.get("description") or "",
    }


def _small_jpeg(data: bytes, side: int = 1024) -> Optional[bytes]:
    """The photo scaled down for the vision model: cheaper, and enough to see a product."""
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(data))
        img.thumbnail((side, side))
        out = io.BytesIO()
        img.convert("RGB").save(out, "JPEG", quality=85)
        return out.getvalue()
    except Exception as e:
        print(f"[InboxMedia] couldn't read a photo for Jane: {e}", flush=True)
        return None


_DESCRIBE = (
    "A customer sent this photo to a business in a chat. The business's assistant can't see it, "
    "so describe it for them in at most three short sentences. If it shows a product: what it is, "
    "colour, material, brand and any readable text, size or quantity. If it is a screenshot, receipt, "
    "payment proof or document: the key details (amounts, dates, names, references, order numbers). "
    "Only what is visible; never guess a price or a brand you can't read. Plain text, no preamble."
)


async def describe_photo(data: bytes) -> str:
    small = _small_jpeg(data)
    if not small:
        return ""
    import openai
    from app.core import ai_models
    from app.core.config import settings
    client = openai.AsyncOpenAI(api_key=settings.jane_ads_openai_key)
    resp = await client.chat.completions.create(
        model=ai_models.SMALL,
        messages=[{"role": "user", "content": [
            {"type": "text", "text": _DESCRIBE},
            {"type": "image_url", "image_url": {
                "url": "data:image/jpeg;base64," + base64.b64encode(small).decode(), "detail": "high"}},
        ]}],
        max_completion_tokens=1200, timeout=40)
    return (resp.choices[0].message.content or "").strip()[:600]


def normalise(platform: str, attachments: list) -> list[dict]:
    """Every attachment in our shape, keeping what Meta sent so it can still be fetched."""
    out = []
    for a in attachments or []:
        if not isinstance(a, dict):
            continue
        kind = a.get("type") or ""
        if platform != "whatsapp":
            kind = _META_KINDS.get(kind, kind)
            # Instagram sends GIFs and stickers as images with a sticker id.
            if (a.get("payload") or {}).get("sticker_id"):
                kind = "sticker"
        out.append({**a, "type": kind})
    return out


async def store_attachments(db, account: dict, message_id: str) -> int:
    """Fetch, keep and (for photos) describe every file on one inbound message. Never raises:
    a file we couldn't get is marked so the inbox says so, and the message itself is safe."""
    from bson import ObjectId
    if not ObjectId.is_valid(message_id):
        return 0
    msg = await db[MESSAGES].find_one({"_id": ObjectId(message_id)}, {"attachments": 1, "workspace_id": 1})
    atts = normalise(account.get("platform") or "", (msg or {}).get("attachments") or [])
    if not atts:
        return 0
    platform, token = account.get("platform") or "", account.get("access_token") or ""
    stored = 0
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        for att in atts:
            if att.get("key") or att.get("type") not in _KINDS:
                continue
            try:
                if not _bucket():
                    raise ValueError("no media bucket configured")
                data, mime = await _fetch(client, platform, att, token)
                mime = (att.get("mime_type") or mime or "").split(";")[0].strip()
                key = f"{FOLDER}/{msg['workspace_id']}/{uuid.uuid4().hex}{_ext(mime, att.get('filename', ''))}"
                await _put(key, data, mime, att.get("filename", ""), att["type"])
                att.update({"key": key, "mime_type": mime, "size": len(data), "status": "stored",
                            "stored_at": now()})
                stored += 1
                if att["type"] == "image":
                    try:
                        att["description"] = await describe_photo(data)
                    except Exception as e:      # Jane still answers, just without seeing it
                        print(f"[InboxMedia] couldn't describe a photo on {message_id}: {e}", flush=True)
            except ValueError as e:
                att["status"] = "too_large" if str(e) == "too_large" else "unavailable"
                att["error"] = str(e)[:200]
            except Exception as e:
                att["status"] = "unavailable"
                att["error"] = f"{type(e).__name__}: {str(e)[:180]}"
            if att.get("error"):
                print(f"[InboxMedia] {platform} {att.get('type')} on {message_id}: {att['error']}", flush=True)
    await db[MESSAGES].update_one({"_id": ObjectId(message_id)}, {"$set": {"attachments": atts}})
    return stored


_SEEN = {"image": "photo", "sticker": "sticker", "video": "video", "audio": "voice note", "document": "document"}


def as_text(attachments: list) -> str:
    """What Jane reads for the files on a message: the photo descriptions, and a plain note
    for anything she can't look at, so she never answers as if nothing was sent."""
    parts = []
    for a in attachments or []:
        kind = a.get("type") or ""
        if a.get("description"):
            parts.append(f"[The customer's photo shows: {a['description']}]")
        elif kind == "image":
            parts.append("[The customer sent a photo you couldn't see; the team can see it in Onebox.]")
        elif kind in ("video", "audio", "document"):
            name = f" \"{a['filename']}\"" if a.get("filename") else ""
            parts.append(f"[The customer sent a {_SEEN[kind]}{name} you can't open; the team can see it in Onebox.]")
    return " ".join(parts)
