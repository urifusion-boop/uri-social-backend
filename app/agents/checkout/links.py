"""The customer's own link to an order. Jane never types it: a reply gets it added after she has written it."""
from __future__ import annotations

import re

from app.core.config import settings

_ANY = re.compile(r"\s*\(?https?://[^\s)]*/order/?\?t=[\w-]*\)?", re.I)
ASKS = re.compile(r"\b(link|check ?out|pay|payment|address|track|where is my order|receipt)\b", re.I)


def checkout_link(order: dict) -> str:
    """Empty when this environment has no web address, so a link to the wrong site is never sent."""
    base = (settings.WEB_APP_URL or "").strip("'\" ").rstrip("/")
    token = order.get("public_token")
    return f"{base}/order/?t={token}" if base and token else ""


def add_link(text: str, sources: list[dict]) -> str:
    """The reply with the order's real link at the end, and no retyped copy of it."""
    link = next((s["checkout_link"] for s in sources if s.get("checkout_link")), "")
    if not text or not link:
        return text
    return f"{_ANY.sub('', text).rstrip()}\n\n{link}"
