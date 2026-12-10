"""What the ad said, for a chat that started from an ad.

Meta sends the ad's words with the first message only sometimes (Messenger's ads_context_data,
WhatsApp's referral headline/body). When it doesn't, Jane would only know "they came from an ad".
This fills the gap, in this order:

1. the words Meta sent with the message (already on the conversation as source_ad_text);
2. the copy Uri saved when it launched the ad (jane_ads_meta_campaigns.ad_copies);
3. the ad itself from Meta's Graph API: with Uri's own ads token for an ad Jane launched; else the
   business's connected Facebook ads account (ads it runs itself), then Uri's token (ads Uri's team
   made by hand in Uri's account). A post run as an ad has its words on the post, so that is read too.

A result (or "nothing found") is remembered per workspace and ad, and on the conversation, so Meta
is asked at most once per ad and window. Nothing here may ever stop or slow a reply for long: every
call has a short timeout and every failure just means "the wording wasn't shared".
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx

from .entities import CONVERSATIONS
from .ingest import ad_text

CACHE = "inbox_ad_copy_cache"
CAMPAIGNS = "jane_ads_meta_campaigns"
RETRY_AFTER = timedelta(hours=6)        # a lookup that found nothing is tried again after this
TIMEOUT = 6.0                           # seconds per Graph call; the reply waits on it once per ad

_CREATIVE_FIELDS = ("creative{title,body,object_story_spec,asset_feed_spec,"
                    "effective_object_story_id,object_story_id}")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(at) -> Optional[datetime]:
    if not isinstance(at, datetime):
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _looks_like_link(text) -> bool:
    t = str(text or "").strip().lower()
    return bool(t) and " " not in t and ("." in t or "/" in t) and not t.endswith(".")


def words_of(creative: dict) -> str:
    """The headline, main text and description of a Graph ad creative, wherever Meta put them."""
    creative = creative or {}
    spec = creative.get("object_story_spec") or {}
    link = spec.get("link_data") or {}
    video = spec.get("video_data") or {}
    photo = spec.get("photo_data") or {}
    feed = creative.get("asset_feed_spec") or {}

    def first(items) -> str:
        return next((str(i.get("text") or "") for i in (items or []) if isinstance(i, dict) and i.get("text")), "")

    headline = creative.get("title") or link.get("name") or video.get("title") or first(feed.get("titles"))
    body = (creative.get("body") or link.get("message") or video.get("message") or photo.get("caption")
            or first(feed.get("bodies")))
    description = link.get("description") or video.get("link_description") or first(feed.get("descriptions"))
    if headline and body and headline.strip().lower() in body.strip().lower():
        headline = ""
    if _looks_like_link(headline):              # Meta fills a link ad's headline with its domain
        headline = ""
    if _looks_like_link(description):
        description = ""
    return ad_text(headline, body, description)


def saved_copy(record: Optional[dict], ad_id: str) -> str:
    """The copy Uri saved for this ad at launch, if any."""
    for c in (record or {}).get("ad_copies") or []:
        if str(c.get("ad_id")) == str(ad_id) and (c.get("text") or "").strip():
            return ad_text(c.get("headline"), c.get("text"), c.get("description"))
    return ""


async def _graph(client: httpx.AsyncClient, base: str, object_id: str, fields: str, token: str) -> dict:
    resp = await client.get(f"{base}/{object_id}", params={"fields": fields, "access_token": token})
    data = resp.json()
    if not isinstance(data, dict) or data.get("error"):
        raise LookupError(((data or {}).get("error") or {}).get("message", "Graph error"))
    return data


async def from_meta(ad_id: str, tokens: list[str], page_tokens: list[str], *, base: str,
                    client: Optional[httpx.AsyncClient] = None) -> str:
    """The ad's words straight from Meta. Tries each token until one can read the ad; a post run as
    an ad is read from the post (its caption), which needs a Page token or the ads token."""
    own = client is None
    client = client or httpx.AsyncClient(timeout=TIMEOUT)
    try:
        for token in [t for t in dict.fromkeys(tokens) if t]:
            try:
                creative = (await _graph(client, base, ad_id, _CREATIVE_FIELDS, token)).get("creative") or {}
            except Exception as e:
                print(f"[Onebox] ad {ad_id}: Meta wouldn't show the ad with this token ({e})", flush=True)
                continue
            said = words_of(creative)
            if said:
                return said
            story = creative.get("effective_object_story_id") or creative.get("object_story_id")
            if not story:
                return ""
            for post_token in [t for t in dict.fromkeys([*page_tokens, token]) if t]:
                try:
                    post = await _graph(client, base, story, "message", post_token)
                except Exception as e:
                    print(f"[Onebox] ad {ad_id}: couldn't read its post {story} ({e})", flush=True)
                    continue
                if (post.get("message") or "").strip():
                    return ad_text(post["message"])
            return ""
        return ""
    finally:
        if own:
            await client.aclose()


async def _tokens(db, workspace_id: str, record: Optional[dict]) -> tuple[list[str], list[str]]:
    """Who may read this ad: Uri's own ads token for an ad Uri launched, and the business's
    connected Facebook ads account (its user token for the ad, its Page token for the post)."""
    from app.core.config import settings
    tokens, page_tokens = [], []
    if record is not None and settings.META_ADS_ACCESS_TOKEN:      # Jane launched it: Uri's account
        tokens.append(settings.META_ADS_ACCESS_TOKEN)
    try:
        from app.agents.jane_ads.ads_connection import get_ads_connection
        from .agent import _owner_of
        conn = await get_ads_connection(db, await _owner_of(db, workspace_id), workspace_id) or {}
        tokens += [conn.get("user_access_token") or "", conn.get("page_access_token") or ""]
        page_tokens.append(conn.get("page_access_token") or "")
    except Exception as e:
        print(f"[Onebox] ads connection lookup failed for {workspace_id}: {e}", flush=True)
    # Last: Uri's own account also runs ads made by hand in Ads Manager for clients, which have no
    # Jane record. The token reads only Uri's account, so for anyone else's ad it just gets refused.
    if record is None and settings.META_ADS_ACCESS_TOKEN:
        tokens.append(settings.META_ADS_ACCESS_TOKEN)
    return [t for t in tokens if t], [t for t in page_tokens if t]


async def resolve(db, workspace_id: str, conv: Optional[dict], *, fetch=from_meta) -> str:
    """What the ad behind this chat said, or "" when nobody can tell. Never raises."""
    conv = conv or {}
    ad_id = str(conv.get("source_ad_id") or "")
    if not ad_id:
        return ""
    if (conv.get("source_ad_text") or "").strip():
        return conv["source_ad_text"].strip()
    try:
        key = {"workspace_id": workspace_id, "ad_id": ad_id}
        cached = await db[CACHE].find_one(key)
        if cached and cached.get("text"):
            said, how = cached["text"], cached.get("source", "cache")
        elif cached and (_aware(cached.get("checked_at")) or _now()) > _now() - RETRY_AFTER:
            return ""
        else:
            record = await db[CAMPAIGNS].find_one({"$or": [{"ad_ids": ad_id}, {"ad_id": ad_id}]},
                                                  {"_id": 0, "ad_copies": 1, "brand_id": 1})
            said, how = saved_copy(record, ad_id), "launch"
            if not said:
                from app.core.config import settings
                tokens, page_tokens = await _tokens(db, workspace_id, record)
                how = "meta"
                said = await fetch(ad_id, tokens, page_tokens,
                                   base=f"https://graph.facebook.com/{settings.FACEBOOK_API_VERSION}") if tokens else ""
            await db[CACHE].update_one(key, {"$set": {"text": said, "source": how if said else "",
                                                      "checked_at": _now()}}, upsert=True)
        if said and conv.get("_id") is not None:
            await db[CONVERSATIONS].update_one(
                {"_id": conv["_id"], "source_ad_text": {"$in": ["", None]}},
                {"$set": {"source_ad_text": said, "source_ad_text_from": how}})
        return said
    except Exception as e:                      # the ad's wording must never stop a reply
        print(f"[Onebox] ad wording lookup failed for ad {ad_id}: {e}", flush=True)
        return ""


async def ensure_indexes(db) -> None:
    await db[CACHE].create_index([("workspace_id", 1), ("ad_id", 1)], unique=True)
    await db[CAMPAIGNS].create_index("ad_ids")      # finding an ad's campaign; ad_id is always in ad_ids
