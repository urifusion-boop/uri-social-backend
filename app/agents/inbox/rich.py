"""Messages with something to tap: a button to an order, buy buttons under a product, a list of options.

WhatsApp, Messenger and Instagram each have their own shape and limits. Whatever a platform won't take goes
out as the plain words instead, so a button is never the only way to go on: everything here can also be typed.

`extras` travel on the conversation given to a transport (send.py), never stored on it:
  link_label  what the button to the order says
  replies     [(id, title)] quick answers under the message
  choices     {"body", "button", "rows": [(id, title, detail)]} a list to pick from"""
from __future__ import annotations

import re
from typing import Any, Optional

PREFIX = "uri:"                 # every id Uri puts on a button; a tap on anyone else's button is just words
TITLE = 20
WHATSAPP_BODY, META_BODY = 1024, 640
_ORDER_LINK = re.compile(r"\s*(https?://[^\s]+/order/?\?t=[\w-]+)\s*$")
# An order link or a shop link at the very end of a message becomes a button to tap.
_LINK_AT_END = re.compile(r"\s*(https?://[^\s]+/(?:order/?\?t=[\w-]+|shop/?\?s=[\w.%&=-]+))\s*$")
# The same link anywhere in the message: a customer must never see a raw link, so wherever it sits it is
# lifted out into a button and the words around it are stitched back together.
_LINK_ANYWHERE = re.compile(r"https?://[^\s]+/(?:order/?\?t=[\w-]+|shop/?\?s=[\w.%&=-]+)")
_TAP_BELOW = "Tap the button below 👇"


def tapped(value: Any) -> str:
    """The id of a button Uri sent, "" for anything else."""
    value = str(value or "")
    return value[:200] if value.startswith(PREFIX) else ""


def short(text: str, limit: int = TITLE) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def split_link(text: str) -> tuple[str, str]:
    """("the words", "the link") when a message carries an order or shop link — at the end, or anywhere
    inside it. The link is always lifted out so it goes out as a button, never as raw text."""
    text = text or ""
    found = _LINK_AT_END.search(text)
    if found:
        return text[:found.start()].rstrip(), found.group(1)
    mid = _LINK_ANYWHERE.search(text)
    if not mid:
        return text, ""
    body = (text[:mid.start()].rstrip() + "\n" + text[mid.end():].lstrip()).strip()
    return re.sub(r"\n{3,}", "\n\n", body), mid.group(0)


def _button_label(link: str, given: str = "") -> str:
    """What the button to a trailing link should say when nothing else was set."""
    if given:
        return given
    return "See all items" if "/shop/" in link else "See your order"


def whatsapp(text: str, extras: dict) -> Optional[dict]:
    """The interactive message for this text, None when plain words are right."""
    choices, replies = extras.get("choices"), extras.get("replies")
    if choices:
        rows = [{"id": i, "title": short(t, 24), **({"description": short(d, 72)} if d else {})} for i, t, d in choices["rows"][:10]]
        return {"type": "list", "body": {"text": choices["body"][:WHATSAPP_BODY]},
                "action": {"button": short(choices["button"]), "sections": [{"rows": rows}]}}
    if replies and text and len(text) <= WHATSAPP_BODY:
        return {"type": "button", "body": {"text": text}, "action": {"buttons": _reply_buttons(replies)}}
    body, link = split_link(text)
    if link and len(body) <= WHATSAPP_BODY:
        return {"type": "cta_url", "body": {"text": body or _TAP_BELOW},
                "action": {"name": "cta_url", "parameters": {"display_text": short(_button_label(link, extras.get("link_label"))), "url": link}}}
    return None


def _reply_buttons(replies: list) -> list[dict]:
    return [{"type": "reply", "reply": {"id": i, "title": short(t)}} for i, t in replies[:3]]


def whatsapp_photo(url: str, caption: str, replies: list) -> dict:
    """A product photo with buy buttons under it."""
    return {"type": "button", "header": {"type": "image", "image": {"link": url}}, "body": {"text": caption[:WHATSAPP_BODY]},
            "action": {"buttons": _reply_buttons(replies)}}


def meta(platform: str, text: str, extras: dict) -> Optional[dict]:
    """The `message` for Messenger or Instagram, None when plain words are right."""
    choices = extras.get("choices")
    replies = [(i, t) for i, t, _ in choices["rows"]] if choices else extras.get("replies")
    if replies:                # the words show everywhere; Instagram on a computer leaves out the buttons
        return {"text": text, "quick_replies": [{"content_type": "text", "title": short(t), "payload": i} for i, t in replies[:13]]}
    body, link = split_link(text)
    # Instagram's website doesn't show a message with a link button at all, so there the link stays in the words.
    if platform == "facebook" and link and len(body) <= META_BODY:
        return {"attachment": {"type": "template", "payload": {"template_type": "button", "text": body or _TAP_BELOW, "buttons": [
            {"type": "web_url", "url": link, "title": short(_button_label(link, extras.get("link_label")))}]}}}
    return None
