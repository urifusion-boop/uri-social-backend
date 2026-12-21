"""
Unified Inbox — the one place that talks to Meta when replying.

Kept deliberately thin: it turns a conversation into a Graph call and returns the
provider's message id. Every decision about WHETHER to send lives in send.py, so this
can be swapped for a fake in tests without losing any of that logic.
"""
from __future__ import annotations

import httpx

from app.core.config import settings

from .entities import Kind, Platform
from .send import ProviderTimeout

TIMEOUT = httpx.Timeout(15.0)


def _graph_base() -> str:
    version = getattr(settings, "FACEBOOK_API_VERSION", "") or "v21.0"
    return f"https://graph.facebook.com/{version}"


async def meta_transport(conv: dict, account: dict, text: str) -> str:
    """Send one reply. Returns the provider's message id.

    Raises ProviderTimeout when Meta never answered — that is NOT the same as a
    rejection, and send.py records it differently for exactly that reason.
    """
    if conv.get("platform") == Platform.WHATSAPP.value:
        from .whatsapp import send_text
        return await send_text(account, conv.get("external_thread_id") or "", text, *([conv["_extras"]] if conv.get("_extras") else []))

    token = account.get("access_token") or ""
    if not token:
        raise Exception("no access token for this channel account")

    base, card = _graph_base(), None

    if conv.get("kind") == Kind.COMMENT.value:
        target = conv.get("_reply_to") or ""
        if not target:
            raise Exception("no comment to reply to")
        # Instagram replies live under /replies; a Page comment is a child comment.
        path = "replies" if conv.get("platform") == Platform.INSTAGRAM.value else "comments"
        url = f"{base}/{target}/{path}"
        payload = {"message": text, "access_token": token}
    else:
        # Instagram DMs are sent through the PAGE too — posting to the Instagram
        # user id fails. external_account_id is the webhook routing key, not this.
        page_id = account.get("page_id") or account.get("external_account_id") or ""
        recipient = conv.get("external_thread_id") or ""
        if not (page_id and recipient):
            raise Exception("missing page id or recipient for a direct message")
        url = f"{base}/{page_id}/messages"
        from . import rich
        card = rich.meta(conv.get("platform") or "", text, conv.get("_extras") or {})
        payload = {
            "recipient": {"id": recipient},
            "message": card or {"text": text},
            # RESPONSE marks this as a reply inside the 24-hour window, which is the
            # only kind of free-form send we make.
            "messaging_type": "RESPONSE",
            "access_token": token,
        }

    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            r = await client.post(url, json=payload)
            if card and 400 <= r.status_code < 500:         # Meta won't take the button: the words go on their own
                print(f"[Inbox] sent without its button: {r.text[:200]}", flush=True)
                r = await client.post(url, json={**payload, "message": {"text": text}})
    except (httpx.TimeoutException, httpx.TransportError) as e:
        raise ProviderTimeout(str(e)) from e

    if r.status_code >= 400:
        detail = ""
        try:
            detail = (r.json().get("error") or {}).get("message", "")
        except ValueError:
            detail = r.text[:200]
        raise Exception(f"Meta rejected the reply: {detail or r.status_code}")

    body = r.json()
    return body.get("message_id") or body.get("id") or ""


async def meta_private_reply(account: dict, comment_id: str, text: str) -> dict:
    """Send one private DM to the author of a public comment. Meta allows a single
    private reply per comment, within 7 days of it. Returns {message_id, recipient_id}."""
    token = account.get("access_token") or ""
    page_id = account.get("page_id") or account.get("external_account_id") or ""
    if not (token and page_id and comment_id):
        raise Exception("missing token, page or comment for a private reply")
    payload = {"recipient": {"comment_id": comment_id}, "message": {"text": text}, "access_token": token}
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
        raise Exception(f"Meta rejected the private reply: {detail or r.status_code}")
    body = r.json()
    return {"message_id": body.get("message_id") or "", "recipient_id": body.get("recipient_id") or ""}
