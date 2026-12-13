"""What Jane knows from the business's own website.

The Playbook is a summary the owner filled in once; the website is what the business says today
(plans, prices, menus, services, how to start). Jane reads it with the same safe crawler brand
set-up uses (SSRF-checked, robots-aware, capped in pages, bytes and time), keeps it as short
passages, refreshes it weekly in the background, and picks the few passages that matter for each
message. Nothing here ever blocks a reply: no site, or a failed read, simply means no passages.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Optional

PAGES = "inbox_site_pages"          # one doc per passage
META = "inbox_site_meta"            # one doc per workspace: url, status, when read
REFRESH_AFTER = timedelta(days=7)
RETRY_AFTER = timedelta(hours=6)
STUCK_AFTER = timedelta(minutes=15)
CHUNK_CHARS = 900
MAX_CHUNKS = 120
TOP_K = 3

_WORD = re.compile(r"[a-z0-9₦$]+(?:[.,][0-9]+)*")
_STOP = set("""a an and are as at be but by can do does for from get got have how i if in is it its just me my
no not of on or our so than that the their them then there these they this to too us was we what when where which
who why will with you your yours please pls abeg hi hello hey""".split())
_PRICE = re.compile(r"(₦|\bn\s?\d|\bngn\b|\$\s?\d|\d[\d,]*\s?(naira|k)\b)", re.I)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(at: Optional[datetime]) -> Optional[datetime]:
    return at.replace(tzinfo=timezone.utc) if at and at.tzinfo is None else at


def words(text: str) -> list[str]:
    return [w for w in _WORD.findall((text or "").lower()) if w not in _STOP and len(w) > 1]


def chunk_page(title: str, url: str, text: str) -> list[dict]:
    """A page as passages of about CHUNK_CHARS, split on sentence ends, each carrying its page title."""
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text:
        return []
    sentences = re.split(r"(?<=[.!?])\s+", text)
    out, cur = [], ""
    for s in sentences:
        if cur and len(cur) + len(s) > CHUNK_CHARS:
            out.append(cur.strip())
            cur = ""
        cur += s + " "
    if cur.strip():
        out.append(cur.strip())
    return [{"title": (title or url)[:80], "url": url, "text": c[:CHUNK_CHARS + 200]} for c in out]


# "How much does it cost?" shares no word with a pricing page ("Starter Plan N30,000"), so the
# stale Playbook range answered instead (quality check, 2026-12-03). A price question pulls
# passages that state prices.
_PRICE_ASK = re.compile(r"\b(how much|cost|costs|price|prices|pricing|fee|fees|charge|charges|rate|rates|"
                        r"cheap|cheaper|cheapest|expensive|afford|affordable|budget|plan|plans|package|packages|subscription|"
                        r"under \d|below \d|less than|discount|naira|dollar|\d+\s?k)\b", re.I)
PRICE_BOOST = 2.5


def asks_price(text: str) -> bool:
    return bool(_PRICE_ASK.search(text or ""))


def rank(chunks: list[dict], query: str, k: int = TOP_K) -> list[dict]:
    """The passages that best match the query (BM25-style word overlap, rarer words count more);
    for a price question, passages that state prices come first."""
    q = words(query)
    if not q or not chunks:
        return []
    price_q = asks_price(query)
    docs = [words(c["title"] + " " + c["text"]) for c in chunks]
    n = len(docs)
    avg = sum(len(d) for d in docs) / n or 1
    df = Counter(w for d in docs for w in set(d))
    scored = []
    for c, d in zip(chunks, docs):
        tf = Counter(d)
        score = 0.0
        for w in set(q):
            if w not in tf:
                continue
            idf = math.log(1 + (n - df[w] + 0.5) / (df[w] + 0.5))
            score += idf * tf[w] * 2.2 / (tf[w] + 1.2 * (0.25 + 0.75 * len(d) / avg))
        if price_q and _PRICE.search(c["text"]):
            score += PRICE_BOOST
        if score > 0:
            scored.append((score, c))
    scored.sort(key=lambda x: -x[0])
    top = [c for _, c in scored[:k]]
    # "How much is it?" names nothing, so a passage with one stray price (an ad budget example) could
    # crowd out the price list. The passage with the most prices always comes along.
    if price_q:
        prices = {i: len(_PRICE.findall(c["text"])) for i, c in enumerate(chunks)}
        best = max(prices, key=lambda i: prices[i])
        if prices[best] > 1 and not any(c is chunks[best] for c in top):
            top = top[:max(k - 1, 0)] + [chunks[best]]
    return top


def as_sources(chunks: list[dict]) -> list[dict]:
    return [{"id": f"site:{i}", "label": f"Website · {c['title'][:50]}", "text": f"{c['title']} ({c['url']}): {c['text']}",
             "approved": False, "price_or_stock": bool(_PRICE.search(c["text"])), "website": True}
            for i, c in enumerate(chunks, 1)]


# ── Reading the site ─────────────────────────────────────────────────────────

class _Quiet:
    """The crawler reports progress to a job; here nobody is watching."""
    async def step(self, *a, **k):
        return None

    async def found(self, *a, **k):
        return None


def _pages_from(site: dict) -> list[tuple[str, str, str]]:
    """(title, url, text) per page from the crawler's combined text."""
    out = []
    for block in (site.get("text") or "").split("=== PAGE (")[1:]:
        head, _, body = block.partition("\n")
        url = head.split("): ", 1)[-1].strip()
        title = ""
        lines = body.split("\n")
        rest = []
        for line in lines:
            if line.startswith("TITLE: ") and not title:
                title = line[7:].strip()
            elif line.startswith(("DESCRIPTION: ", "HEADINGS: ")):
                rest.append(line.split(": ", 1)[1])
            else:
                rest.append(line)
        out.append((title or url, url, " ".join(rest)))
    return out


async def refresh(db, workspace_id: str, url: str) -> dict:
    """Read the site now and replace what Jane knows from it. Returns the meta doc."""
    from app.agents.brand_intel.safe_fetch import FetchError, normalize_url
    from app.agents.brand_intel.service import _crawl

    await db[META].update_one({"workspace_id": workspace_id},
                              {"$set": {"url": url, "status": "reading", "started_at": _now()}}, upsert=True)
    try:
        site = await _crawl(normalize_url(url), _Quiet())
        chunks = [c for title, page_url, text in _pages_from(site) for c in chunk_page(title, page_url, text)]
        chunks = chunks[:MAX_CHUNKS]
        await db[PAGES].delete_many({"workspace_id": workspace_id})
        if chunks:
            await db[PAGES].insert_many([{"workspace_id": workspace_id, **c, "at": _now()} for c in chunks])
        meta = {"status": "ready", "read_at": _now(), "pages": len({c["url"] for c in chunks}),
                "passages": len(chunks), "error": ""}
    except FetchError as e:
        meta = {"status": "failed", "read_at": _now(), "error": e.message}
    except Exception as e:
        meta = {"status": "failed", "read_at": _now(), "error": f"{type(e).__name__}"}
        print(f"[SiteKnowledge] {workspace_id}: {type(e).__name__}: {str(e)[:200]}", flush=True)
    await db[META].update_one({"workspace_id": workspace_id}, {"$set": meta})
    return await db[META].find_one({"workspace_id": workspace_id}, {"_id": 0})


async def ensure_indexes(db) -> None:
    # Not unique: DocumentDB refused the unique build on staging ("Non-unique") and the claim in
    # ensure_fresh doesn't need it (find_one_and_update on the existing doc, insert only the first time).
    await db[META].create_index("workspace_id")
    await db[PAGES].create_index("workspace_id")


def website_of(profile: Optional[dict], settings: Optional[dict] = None) -> str:
    """The site Jane reads: the website link the owner gave in What Jane knows, else the Playbook's.
    (Uri's Playbook says www.urisocial.com, which our servers can't reach; urisocial.com works.)"""
    url = str(((settings or {}).get("links") or {}).get("website") or (profile or {}).get("website")
              or (profile or {}).get("default_link") or "").strip()
    return url if re.search(r"[a-z0-9-]+\.[a-z]{2,}", url, re.I) else ""


async def ensure_fresh(db, workspace_id: str, profile: Optional[dict], settings: Optional[dict] = None) -> None:
    """Start a background read when the site was never read, changed, or is a week old."""
    url = website_of(profile, settings)
    if not url:
        return
    meta = await db[META].find_one({"workspace_id": workspace_id}) or {}
    now = _now()
    if meta.get("status") == "reading" and (_aware(meta.get("started_at")) or now) > now - STUCK_AFTER:
        return
    last = _aware(meta.get("read_at"))
    wait = RETRY_AFTER if meta.get("status") == "failed" else REFRESH_AFTER
    if meta.get("url") == url and last and now - last < wait:
        return
    # Claim the read so two messages arriving together start one crawl.
    claimed = await db[META].find_one_and_update(
        {"workspace_id": workspace_id, "$or": [{"status": {"$ne": "reading"}},
                                               {"started_at": {"$lt": now - STUCK_AFTER}}]},
        {"$set": {"status": "reading", "started_at": now, "url": url}}, upsert=False)
    if not claimed:
        if meta:
            return                          # another message already started this read
        try:                                # first read ever: the insert is the claim
            await db[META].insert_one({"workspace_id": workspace_id, "status": "reading", "started_at": now,
                                       "url": url})
        except Exception:
            return
    from .agent import schedule
    schedule(refresh(db, workspace_id, url))


async def relevant(db, workspace_id: str, query: str, k: int = TOP_K) -> list[dict]:
    chunks = await db[PAGES].find({"workspace_id": workspace_id}, {"_id": 0, "title": 1, "url": 1, "text": 1}) \
        .to_list(MAX_CHUNKS)
    return as_sources(rank(chunks, query, k))


async def status(db, workspace_id: str) -> dict:
    meta = await db[META].find_one({"workspace_id": workspace_id}, {"_id": 0}) or {}
    return {"url": meta.get("url", ""), "status": meta.get("status", "never"), "read_at": meta.get("read_at"),
            "pages": meta.get("pages", 0), "passages": meta.get("passages", 0), "error": meta.get("error", "")}
