"""
Website → Brand Playbook.

read_site_job (a background job) reads the business's site and extracts Playbook fields.
compare() lines those findings up against what the Playbook already says, and apply() saves
only the fields the owner picked, recording that each came from the website.

Built to stay cheap at scale: a site is read once per day at most and the result is shared by
every brand that names the same site (sites_cache), each brand can start a limited number of
reads a day, and the whole read is capped in pages, bytes and time.
"""
from __future__ import annotations

import re

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlsplit

import httpx

from app.core.ai_credit import unavailable_message
from app.jobs import queue
from app.jobs.worker import JobError

from . import extractor, social
from . import look
from .html_read import add_colors, pick_pages, read_page, top_colors
from .safe_fetch import TIMEOUT, USER_AGENT, FetchError, fetch, normalize_url, robots_permits, site_key

JOB_TYPE = "website_read"
SITES = "brand_intel_sites"
CACHE_FRESH = timedelta(hours=24)
CACHE_TTL_SECONDS = 7 * 24 * 3600
READS_PER_BRAND_PER_DAY = 10
MAX_EXTRA_PAGES = 9
PAGE_TEXT_CHARS = 5_000
READ_DEADLINE_SECONDS = 75

_KIND_LABELS = {"about": "About", "services": "Services", "products": "Products", "pricing": "Pricing",
                "contact": "Contact", "faq": "FAQ", "reviews": "Reviews"}

# Labels and sections the Playbook already uses, plus the fields only this feature fills.
_EXTRA_FIELDS = {
    "derived_voice": ("Brand voice", "Brand Voice"),
    "social_links": ("Social links", "Brand Identity"),
    "customer_location": ("Areas you serve", "Audience"),
    "primary_font": ("Headline font", "Typography"),
    "secondary_font": ("Body font", "Typography"),
}
_TEXT_FIELDS = {k for k, (kind, _) in extractor.FIELDS.items() if kind == "text"} | {"website"}
_LIST_FIELDS = {k for k, (kind, _) in extractor.FIELDS.items() if kind == "list"} | {"brand_colors"}


async def ensure_indexes(db) -> None:
    await db[SITES].create_index("site", unique=True, name="site_unique")
    await db[SITES].create_index("fetched_at", expireAfterSeconds=CACHE_TTL_SECONDS, name="fetched_ttl")


# ── starting a read ────────────────────────────────────────────────────────────

async def start_read(db, *, brand_id: str, user_id: str, url: str = "", force: bool = False,
                     source: str = "website") -> dict:
    """Queue a read for this brand: its website (`url`), or its own connected Instagram or Facebook
    Page (`source`). Asking again while one is running returns that one."""
    since = datetime.now(timezone.utc) - timedelta(days=1)
    recent = await db[queue.COLLECTION].count_documents(
        {"brand_id": brand_id, "type": JOB_TYPE, "created_at": {"$gte": since}})
    if recent >= READS_PER_BRAND_PER_DAY:
        raise FetchError("You've read your website a lot today. Try again tomorrow.", "rate_limited")
    if source in social.SOURCES:
        if not await social.find_connection(db, user_id, brand_id, source):
            name = "Instagram" if source == "instagram" else "Facebook Page"
            raise FetchError(f"Connect your {name} in Connected Accounts first, then Jane can read it.",
                             "not_connected")
        return await queue.enqueue(db, JOB_TYPE, {"source": source, "url": "", "force": True},
                                   brand_id=brand_id, user_id=user_id, key=f"{brand_id}:{source}", max_attempts=3)
    normalized = normalize_url(url)  # FetchError → the router turns it into a 400 with this message
    return await queue.enqueue(
        db, JOB_TYPE, {"url": normalized, "force": force},
        brand_id=brand_id, user_id=user_id, key=f"{brand_id}:{site_key(normalized)}", max_attempts=3)


# ── the job ────────────────────────────────────────────────────────────────────

async def read_site_job(db, job: dict, ctx) -> dict:
    source = job["payload"].get("source") or "website"
    if source in social.SOURCES:
        return await _read_social_job(db, job, ctx, source)
    try:
        url = normalize_url(job["payload"]["url"])
    except FetchError as e:
        raise JobError(e.message, code=e.code)
    key = site_key(url)
    if not job["payload"].get("force"):
        cached = await db[SITES].find_one({"site": key}, {"_id": 0})
        if cached and _fresh(cached.get("fetched_at")):
            await ctx.step("cache", f"Read {key} earlier today", "done")
            await ctx.found(_found_preview(cached.get("fields") or {}))
            return _result(cached)

    await ctx.step("check", f"Checking {key}")
    try:
        site = await asyncio.wait_for(_crawl(url, ctx), timeout=READ_DEADLINE_SECONDS + 15)
    except FetchError as e:
        raise JobError(e.message, code=e.code, retry=e.code in ("timeout", "connect"))
    except asyncio.TimeoutError:
        raise JobError("Your website took too long to read. Try again in a few minutes.", code="timeout", retry=True)

    await ctx.step("understand", "Understanding your business")
    try:
        fields = await extractor.extract(site)
    except extractor.ExtractionUnavailable as e:
        print(f"[brand_intel] extraction failed for {key}: {e}", flush=True)
        raise JobError(await unavailable_message(
            db, "We read your website but couldn't make sense of it just now. Try again shortly.", error=e),
                       code="ai_unavailable", retry=True)
    fields.update(_deterministic_fields(site, fields))
    logo = await find_logo(site.get("logo_candidates") or [], site["url"])
    if logo:
        colors = logo.pop("colors", None)
        fields["logo_url"] = logo
        if colors and "brand_colors" not in fields:
            fields["brand_colors"] = {"value": colors, "basis": "inferred", "page": site["url"]}
    await ctx.step("understand", "Understanding your business", "done", f"Found {len(fields)} things")
    await _pick_look(fields, site, ctx)
    await ctx.found(_found_preview(fields))

    doc = {"site": key, "url": site["url"], "fetched_at": datetime.now(timezone.utc),
           "fields": fields, "pages": site["page_list"], "logo_candidates": site.get("logo_candidates", [])[:5]}
    await db[SITES].update_one({"site": key}, {"$set": doc}, upsert=True)
    await _tell_owner(db, job, key, len(fields))
    return _result(doc)


async def _read_social_job(db, job: dict, ctx, source: str) -> dict:
    """The business's own connected Instagram or Facebook Page, read through Meta's API. Not shared
    across brands (it's the brand's own account), so not cached by site."""
    name = "Instagram" if source == "instagram" else "Facebook Page"
    await ctx.step("check", f"Opening your {name}")
    conn = await social.find_connection(db, job["user_id"], job["brand_id"], source)
    if not conn:
        raise JobError(f"Connect your {name} in Connected Accounts first, then Jane can read it.", code="not_connected")
    try:
        site = await social.read_profile(conn, source)
    except FetchError as e:
        raise JobError(e.message, code=e.code, retry=e.code == "graph_error")
    await ctx.step("check", f"Opening your {name}", "done", site["page_list"][0]["title"])
    await ctx.step("understand", "Understanding your business")
    try:
        fields = await extractor.extract(site)
    except extractor.ExtractionUnavailable as e:
        print(f"[brand_intel] extraction failed for {source}: {e}", flush=True)
        raise JobError(await unavailable_message(
            db, f"We read your {name} but couldn't make sense of it just now. Try again shortly.", error=e),
                       code="ai_unavailable", retry=True)
    fields.update(_deterministic_fields(site, fields))
    fields.pop("website", None)
    if site.get("website_found"):
        fields["website"] = {"value": site["website_found"], "basis": "stated", "page": site["url"]}
    logo = await find_logo(site.get("logo_candidates") or [], site["url"])
    if logo:
        colors = logo.pop("colors", None)
        fields["logo_url"] = logo
        if colors and "brand_colors" not in fields:
            fields["brand_colors"] = {"value": colors, "basis": "inferred", "page": site["url"]}
    await ctx.step("understand", "Understanding your business", "done", f"Found {len(fields)} things")
    await _pick_look(fields, site, ctx)
    await ctx.found(_found_preview(fields))
    doc = {"site": site["url"].replace("https://", ""), "url": site["url"], "fetched_at": datetime.now(timezone.utc),
           "fields": fields, "pages": site["page_list"]}
    await _tell_owner(db, job, doc["site"], len(fields))
    return _result(doc)


LOGO_MIN_PX = 96


async def find_logo(candidates: list[str], page: str) -> Optional[dict]:
    """The first candidate that is a real, reasonably sized image, stored on Uri's own storage (a
    hotlinked logo on someone's site can change or vanish). A guess the owner confirms, never applied
    without them."""
    import io

    from PIL import Image

    from app.utils.s3_upload import upload_bytes

    for url in [c for c in dict.fromkeys(candidates) if c and not c.lower().split("?")[0].endswith((".svg", ".ico"))][:4]:
        try:
            img_page = await fetch(url, accept=("image/",), max_bytes=2_000_000)
            img = Image.open(io.BytesIO(img_page.body))
            w, h = img.size
            if min(w, h) < LOGO_MIN_PX or max(w, h) / max(1, min(w, h)) > 4:
                continue
            buf = io.BytesIO()
            img.convert("RGBA").save(buf, format="PNG")
            stored = await upload_bytes(buf.getvalue(), folder="uri-social/brand-logos", resource_type="image")
            return {"value": stored, "basis": "inferred", "page": page, "colors": logo_colors(img)}
        except Exception:
            continue
    return None


def logo_colors(img, n: int = 3) -> list[str]:
    """The logo's main colours as hex, leaving out near-white, near-black and grey (backgrounds and
    text). Used only where the business has no website colours to go on."""
    small = img.convert("RGBA").resize((64, 64), resample=0)  # nearest: no blended edge colours
    counts: dict[tuple, int] = {}
    for r, g, b, a in small.getdata():
        if a < 128 or max(r, g, b) - min(r, g, b) < 30 or max(r, g, b) < 40 or min(r, g, b) > 225:
            continue
        key = (r // 24 * 24, g // 24 * 24, b // 24 * 24)
        counts[key] = counts.get(key, 0) + 1
    picked = [c for c, k in sorted(counts.items(), key=lambda kv: -kv[1]) if k >= 40][:n]
    return ["#%02X%02X%02X" % c for c in picked]


async def _tell_owner(db, job: dict, site: str, count: int) -> None:
    """The bell: the owner may have left the page while the site was being read."""
    if not job.get("user_id"):
        return
    try:
        from app.services import brand_notifier
        await brand_notifier.notify_in_app(
            db, job["user_id"], job.get("brand_id"), "playbook_ready",
            title="Your Playbook is ready to check",
            message=f"Jane read {site} and found {count} things for your Brand Playbook. Check them before they're used.",
            link="/workspace/?tab=playbook&website_read=1",
            metadata={"read_id": job.get("job_id")})
    except Exception as e:  # a notification must never fail the read
        print(f"[brand_intel] notification failed: {e!r}", flush=True)


async def _crawl(url: str, ctx) -> dict:
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False,
                                 headers={"User-Agent": USER_AGENT, "Accept": "text/html,*/*;q=0.5"}) as client:
        robots = ""
        parts = urlsplit(url)
        try:
            robots = (await fetch(f"{parts.scheme}://{parts.netloc}/robots.txt", accept=("text/plain", "text/html"),
                                  client=client, max_bytes=200_000)).text
        except FetchError as e:
            if e.code in ("dns", "private"):
                raise
        if robots and not robots_permits(robots, parts.path or "/"):
            raise FetchError("Your website asks tools not to read it, so we didn't.", "robots")
        await ctx.step("check", f"Checking {site_key(url)}", "done")

        await ctx.step("home", "Reading your home page")
        home_page = await fetch(url, client=client)
        home = read_page(home_page.text, home_page.url)
        await ctx.step("home", "Reading your home page", "done", home.title[:80])
        await ctx.found([h for h in [home.og.get("site_name") or home.title] if h])

        picks = [(k, u) for k, u in pick_pages(home, MAX_EXTRA_PAGES)
                 if not robots or robots_permits(robots, urlsplit(u).path or "/")]
        reads = [("home", home)]
        if picks:
            names = ", ".join(dict.fromkeys(_KIND_LABELS.get(k, k.title()) for k, _ in picks))
            await ctx.step("pages", f"Reading {names}")
            sem = asyncio.Semaphore(3)

            async def one(kind: str, u: str):
                async with sem:
                    try:
                        p = await fetch(u, client=client)
                        return kind, read_page(p.text, p.url)
                    except FetchError:
                        return None

            done = await asyncio.gather(*(one(k, u) for k, u in picks))
            reads += [d for d in done if d]
            await ctx.step("pages", f"Reading {names}", "done", f"{len(reads) - 1} of {len(picks)} pages read")

        colors_counter = home.colors.copy()
        for css in [s for s in home.stylesheets if site_key(s) == site_key(url)][:2]:
            try:
                sheet = await fetch(css, accept=("text/css",), client=client, max_bytes=300_000)
                add_colors(colors_counter, sheet.text)
            except FetchError:
                continue

    return _compose(url, home_page.url, reads, colors_counter, home)


def _compose(requested: str, final_url: str, reads: list, colors_counter, home) -> dict:
    blocks, socials, jsonld, pages = [], {}, [], []
    for kind, r in reads:
        pages.append(r.url)
        socials = {**r.socials, **socials}
        jsonld += r.jsonld
        head = [f"=== PAGE ({kind}): {r.url}", f"TITLE: {r.title}"]
        if r.description:
            head.append(f"DESCRIPTION: {r.description}")
        if r.headings:
            head.append("HEADINGS: " + " | ".join(r.headings[:15]))
        blocks.append("\n".join(head) + "\n" + r.text[:PAGE_TEXT_CHARS])
    if jsonld:
        import json as _json
        blocks.insert(0, "=== STRUCTURED BUSINESS DATA\n" + _json.dumps(jsonld[:3], ensure_ascii=False)[:3000])
    return {
        "url": final_url, "requested": requested, "text": "\n\n".join(blocks), "pages": pages,
        "page_list": [{"kind": k, "url": r.url, "title": r.title} for k, r in reads],
        "socials": socials, "colors": top_colors(colors_counter, home.theme_color),
        "logo_candidates": home.logo_candidates, "jsonld": jsonld[:3], "lang": home.lang,
    }


async def _pick_look(fields: dict, site: dict, ctx) -> None:
    """Visual style and fonts, chosen to match the business (its post images, when it's a social
    read). Never fails the read: without them the owner simply picks in the Playbook."""
    await ctx.step("look", "Choosing a look for your posts")
    try:
        picked = await look.pick(fields, site)
    except Exception as e:
        print(f"[brand_intel] look not picked: {e!r}", flush=True)
        picked = {}
    for key, value in picked.items():
        fields.setdefault(key, value)
    await ctx.step("look", "Choosing a look for your posts", "done",
                   f"{len(picked.get('style_selections', {}).get('value') or [])} styles" if picked else "")


def _deterministic_fields(site: dict, fields: dict) -> dict:
    """Facts read straight off the page, not from the model."""
    out: dict[str, dict[str, Any]] = {"website": {"value": site["url"], "basis": "stated", "page": site["url"]},
                                      "default_link": {"value": site.get("website_found") or site["url"],
                                                       "basis": "inferred", "page": site["url"]}}
    if site.get("formats"):
        out["preferred_formats"] = {"value": site["formats"], "basis": "stated", "page": site["url"]}
    if site.get("socials"):
        out["social_links"] = {"value": dict(site["socials"]), "basis": "stated", "page": site["url"]}
    if site.get("colors"):
        out["brand_colors"] = {"value": site["colors"], "basis": "inferred", "page": site["url"]}
    if "brand_name" not in fields:
        name = next((j.get("name") for j in site.get("jsonld") or [] if isinstance(j.get("name"), str)), "")
        if name:
            out["brand_name"] = {"value": name[:120], "basis": "stated", "page": site["url"]}
    return out


def _found_preview(fields: dict) -> list[str]:
    prods = (fields.get("key_products_services") or {}).get("value") or []
    bits = [str(p) for p in prods[:6]]
    for k in ("industry", "customer_location"):
        v = (fields.get(k) or {}).get("value")
        if isinstance(v, str) and v:
            bits.append(v)
    return bits


def _result(doc: dict) -> dict:
    return {"site": doc["site"], "url": doc["url"], "read_at": doc["fetched_at"],
            "fields": doc.get("fields") or {}, "pages": doc.get("pages") or []}


def _fresh(at: Optional[datetime]) -> bool:
    if not at:
        return False
    at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - at < CACHE_FRESH


# ── comparing with the Playbook, and applying ──────────────────────────────────

def _labels() -> dict[str, tuple[str, str]]:
    from app.agents.social_media_manager.services.playbook_health import FIELDS as PLAYBOOK_FIELDS
    labels = {f["key"]: (f["label"], f["section"]) for f in PLAYBOOK_FIELDS}
    labels.update(_EXTRA_FIELDS)
    return labels


def _norm(v: Any) -> Any:
    if isinstance(v, str):
        return " ".join(v.lower().split())
    if isinstance(v, list):
        return sorted(_norm(x) for x in v if x)
    if isinstance(v, dict):
        return {k: _norm(x) for k, x in v.items() if x}
    return v


def _empty(v: Any) -> bool:
    return v in (None, "", [], {})


def compare(fields: dict, profile: dict) -> list[dict]:
    """Each finding next to what the Playbook has now. status: new (Playbook empty), same, or
    different. Only new findings start selected: nothing the owner wrote is replaced by default."""
    labels = _labels()
    rows = []
    for key, f in fields.items():
        current = profile.get(key)
        found = f["value"]
        if _empty(current):
            status = "new"
        elif _norm(current) == _norm(found):
            status = "same"
        elif isinstance(found, list) and isinstance(current, list) and set(_norm(found)) <= set(_norm(current)):
            status = "same"
        elif isinstance(found, dict) and isinstance(current, dict) and all(current.get(k) for k in found):
            status = "same"
        else:
            status = "different"
        label, section = labels.get(key, (key.replace("_", " ").capitalize(), "Brand Identity"))
        rows.append({"key": key, "label": label, "section": section, "found": found, "current": current,
                     "basis": f["basis"], "page": f.get("page", ""), "status": status,
                     "selected": status == "new",
                     "merge": isinstance(found, (list, dict))})
    order = ["Brand Identity", "Business Details", "Audience", "Brand Voice", "Brand Colors", "Visual Style",
             "Typography", "Content Strategy", "Call to Action", "Language & Region"]
    rows.sort(key=lambda r: (order.index(r["section"]) if r["section"] in order else 99))
    return rows


def build_update(fields: dict, chosen: list[str], profile: dict, edits: Optional[dict] = None,
                 now: Optional[datetime] = None) -> dict:
    """The partial Playbook save for the chosen fields. Lists and social links are added to what
    the owner already has, never replacing it; text replaces. Each applied field is recorded in
    field_sources so the Playbook can show "From your website" until the owner changes it."""
    now = now or datetime.now(timezone.utc)
    edits = edits or {}
    data: dict[str, Any] = {}
    sources = dict(profile.get("field_sources") or {})
    for key in chosen:
        if key not in fields:
            continue
        edited = key in edits and _edit_ok(key, edits[key], fields[key]["value"])
        value = _clean_edit(edits[key]) if edited else fields[key]["value"]
        current = profile.get(key)
        if isinstance(value, list):
            existing = [x for x in (current or []) if x] if isinstance(current, list) else []
            seen = {_norm(x) for x in existing}
            value = existing + [x for x in value if _norm(x) not in seen]
        elif isinstance(value, dict):
            value = {**{k: v for k, v in value.items() if v}, **{k: v for k, v in (current or {}).items() if v}} \
                if isinstance(current, dict) else value
        data[key] = value
        data.update(look.companions(key, value, profile))
        sources[key] = {"source": "you" if edited else "website",
                        "basis": "stated" if edited else fields[key]["basis"],
                        "page": fields[key].get("page", ""), "value": value, "at": now.isoformat()}
    if data:
        data["field_sources"] = sources
    return data


_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")


def _edit_ok(key: str, value: Any, found: Any) -> bool:
    """An owner's edit has the same shape as what was found: words for words, a list for a list,
    colours as #RRGGBB, a logo as an https image address. Anything else is ignored."""
    if isinstance(found, list):
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            return False
        if key == "brand_colors":
            return all(_HEX.match(v.strip()) for v in value)
        return True
    if isinstance(found, str):
        if not isinstance(value, str) or not value.strip():
            return False
        if key == "logo_url":
            return value.startswith("https://") and len(value) < 1000
        return True
    return False


def _clean_edit(value: Any) -> Any:
    if isinstance(value, list):
        return list(dict.fromkeys(" ".join(v.split())[:200] for v in value if v.strip()))[:20]
    return value.strip()[:4000]


def source_of(profile: dict, key: str) -> str:
    """'website' or 'guess' while a field still holds what the website gave it; 'you' once the
    owner has changed it (or never took it from the website)."""
    s = (profile.get("field_sources") or {}).get(key)
    if not s or s.get("source") != "website":
        return "you"
    if _norm(s.get("value")) != _norm(profile.get(key)):
        return "you"
    return "guess" if s.get("basis") == "inferred" else "website"
