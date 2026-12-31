"""
Jane + Ads — ad creative generation (split-doc 1.6).

Three sources, matching how normal content creation already works on the platform
(PRD Part D2) and how the competitive tools (AdCreative.ai, Canva, Meta Advantage+)
converge: brand-kit-anchored generation, your own uploaded media, or reusing
something you already made:

  1. GENERATE (default) — pulls the SAME brand playbook normal posts use (colours,
     voice, industry, region, audience from BrandProfileService) and weaves it into
     the ad image prompt, so ads look like the brand instead of a generic template.
  2. UPLOAD — the user's own photo/video (already uploaded via the existing
     /upload-user-content flow) becomes the creative directly.
  3. DRAFT — an existing content draft the user already generated and liked.

DELIBERATE DEVIATION from a first attempt: GENERATE does NOT delegate straight to
`ImageContentService._generate_platform_image` (the function normal organic posts
use). That function's own internal brief-writing step decides POSTER-vs-PHOTO and a
TEXT_LEVEL itself, tuned for organic content where a bold on-image headline is often
desirable — and it could not be reliably steered away from baking a full headline/
subtext/"link in bio" poster into the ad image, even with an explicit "no text"
instruction (verified: it still rendered one). A paid ad must NOT bake its message
into the image — the headline/primary_text/CTA are separate fields the ad platform
lays over it. So GENERATE reuses the brand DATA (the playbook) via a direct,
controlled image call instead of the organic-content TEMPLATE pipeline.

Whatever the source, Jane always writes fresh ad copy and attaches the CTA for the
brand's chosen ad destination (destination.py) — the customer picks where the tap
lands, not the button wording.

Copy-writing + image generation are live (LLM); `assemble_creative`, `_as_ad_content`,
and the draft-summary mapping are pure and unit-tested.
"""
from __future__ import annotations
from app.core import ai_models

from app.core.ai_credit import is_out_of_credit
import json
import uuid
from typing import Any, Optional

import openai

from app.core.config import settings

from .destination import (DEFAULT_DESTINATION, coerce_type, copy_action,
                          copy_action_examples, cta_label, image_cta)
from .models import AdCopy, AdCreative, CreativeSource, GeoMode, GeoPlan, ShootScript, ShootShot


# Ads are always vertical (CTWA/Stories placements) regardless of which ad platform
# the campaign ultimately runs on — "instagram"+"story" is the engine's 9:16 spec.
_AD_IMAGE_PLATFORM = "instagram"
_AD_IMAGE_TYPE = "story"


# ── Brand context (reuse the same playbook normal posts use) ──────────────────

async def get_brand_context(user_id: str, db, brand_id: Optional[str] = None) -> dict:
    """Fetch and convert the brand profile the same way normal content generation
    does, so ads inherit brand voice, colours, fonts, and audience — not a generic
    style. Returns {} if there's no profile (falls back to generic generation)."""
    if not user_id or db is None:
        return {}
    from app.agents.social_media_manager.services.brand_profile_service import BrandProfileService
    from app.agents.social_media_manager.services.style_library import pick_next_style
    try:
        resp = await BrandProfileService.get(user_id, db, brand_id)
        profile = resp.get("responseData") if isinstance(resp, dict) else None
        bc = BrandProfileService.to_brand_context(profile)
        if not bc:
            return bc
        # Where this brand's profile lives, so ad generation can save rotation
        # state (e.g. which preferred ad format is next) back to it. A private
        # key on purpose: brand_id/user_id on brand_context already mean
        # "which business" to the ad caps and must not change.
        profile_brand_id = (profile or {}).get("brand_id")
        bc = {
            **bc,
            "_profile_scope": (
                {"brand_id": profile_brand_id} if profile_brand_id
                # Older personal profiles carry no brand_id at all.
                else {"user_id": user_id, "brand_id": {"$exists": False}}
            ),
        }
        # Organic content always picks a style (the brand's own rotation, or a
        # sensible default) before generating — ads never did, silently falling
        # back to _generate_platform_image's generic "immersive" composition with
        # no style_desc at all, a real, visible quality gap versus organic posts
        # from the same brand. Same selection the organic flow uses, so an ad
        # image looks as considered as a normal post.
        style_selections = bc.get("style_selections") or []
        style_fragments = (profile or {}).get("style_prompt_fragments") or []
        slug, fragment, _ = pick_next_style(
            style_selections, bc.get("style_rotation_index", 0), bc.get("industry", ""), style_fragments,
        )
        if fragment:
            bc = {**bc, "style_prompt_fragment": fragment, "style_slug": slug}
        return bc
    except Exception as e:
        print(f"[Creative] brand context error: {e}", flush=True)
        return {}


# ── Copy (LLM writes it, voice-matched to the brand when available) ──────────

def _brand_prompt_bits(bc: dict) -> str:
    """Turn the brand playbook into short prompt fragments — shared by the copy and
    image prompts so both draw on the SAME brand data."""
    bits = []
    if bc.get("brand_voice"):
        bits.append(f"Brand voice: {bc['brand_voice']}.")
    if bc.get("target_audience"):
        bits.append(f"Audience: {bc['target_audience']}.")
    if bc.get("industry"):
        bits.append(f"Industry: {bc['industry']}.")
    if bc.get("region"):
        bits.append(f"Market: {bc['region']}.")
    if bc.get("brand_colors"):
        bits.append(f"Brand colours: {', '.join(bc['brand_colors'][:3])}.")
    return " ".join(bits)


def _brand_copy_bits(bc: dict) -> str:
    """_brand_prompt_bits plus the shared Brand Brief, for prompts that WRITE
    (ad copy, shoot scripts): hard rules (avoid topics, banned words, compliance,
    language), what the business offers, and what's happening right now.

    Never use this for an image prompt — rules and promotions are words, and
    words in an image prompt get painted into the picture. Image prompts keep
    _brand_prompt_bits. And no audience tier here either: who an ad targets is
    delivery context and must never be written into ad copy (see the leakage
    check in write_ad_copy)."""
    from app.agents.social_media_manager.services import brand_brief
    bits = _brand_prompt_bits(bc)
    brief = brand_brief.build(bc, sections=("rules", "offer", "pulse"), kind="ads")
    return bits + (("\n" + brief) if brief else "")


def _brand_color_directive(bc: dict) -> str:
    """A forceful (not a passing mention) instruction that the scene's props/wardrobe/
    decor actually carry the brand's colours — matches how normal content generation
    treats brand colours as a hard requirement, not a suggestion."""
    colors = bc.get("brand_colors") or []
    if not colors:
        return ""
    return (
        f" The brand's colours ({', '.join(colors[:3])}) MUST be visibly prominent in "
        "the scene — reflected in clothing, props, decor, packaging, or lighting accents, "
        "not just present in the background."
    )


def _logo_reserve_directive(bc: dict) -> str:
    """Leave a real, unobstructed corner for the brand logo to be composited onto
    the finished image afterward (see generate_ad_image) — mirrors the logo-zone
    reservation normal content generation does before its own overlay step."""
    if not bc.get("logo_url"):
        return ""
    position = (bc.get("logo_position") or "bottom_right").replace("_", " ")
    return (
        f" Leave the {position} corner visually clear (no faces, text, or busy detail "
        "there) — a brand logo will be composited onto that corner afterward. Don't mark "
        "that corner in any way (no dotted or dashed lines, outline, box, border or placeholder) — "
        "it must look like ordinary background."
    )


def _location_prompt_bit(city: str, category: str = "") -> str:
    """Ground the ad's visual setting in the real place it targets — without this,
    the image model defaults to a generic global stock-photo look. Two failure modes
    to guard against, both seen in testing:
      1. Generic Western/European café aesthetic (fixed by naming the real city).
      2. Overcorrecting into a rundown/rural stereotype for ANY Nigerian location —
         a developed commercial area (e.g. Ikeja's malls, GRA, business district)
         must not default to a run-down market street. The setting's quality must
         also match the business itself (a fine-dining restaurant looks upscale
         wherever it is), not just the city name."""
    biz_tier = (f"The setting's quality must also match the business itself — a "
                f"{category} should look how a real {category} of that caliber "
                f"actually looks, in that specific area. " if category else "")
    if city:
        return (
            f"Location: {city}, Nigeria. Use your real knowledge of what {city} "
            f"specifically looks like — its actual buildings, streets, and level of "
            f"development (whether that's a modern business district, a mall, an "
            f"upscale estate, or a busy commercial street) — real Nigerian people "
            f"(skin tones, hairstyles, everyday clothing). {biz_tier}"
            "Do NOT default to a generic rundown or rural stereotype just because "
            "it's Nigeria, and do NOT default to a generic Western/European look either "
            f"— depict {city} as it actually, specifically is."
        )
    return (
        f"Location: Nigeria — a real, contemporary Nigerian setting with real Nigerian "
        f"people. {biz_tier}Not a generic Western/European look, and not a generic "
        "rundown/rural stereotype either — depict a real, specific, credible place."
    )


def service_area_from_geo(geo: Optional[GeoPlan], fallback_city: str = "") -> str:
    """The one place a location legitimately belongs in ad COPY — never the raw
    geo-target used for targeting/image-grounding. Confirmed live bug: a campaign
    targeting Lekki, aimed at 'creative professionals', produced copy reading 'Lekki
    creatives' — the targeting parameter and an internal audience label, both
    written straight into the ad. `service_area` is the same place name in a
    different, customer-facing role: 'I deliver around X', not 'ad for X people'.
    Empty for NON_LOCAL (nothing to tell a customer — geography isn't how they'll
    find or reach the business)."""
    if geo is not None:
        if geo.mode == GeoMode.NON_LOCAL:
            return ""
        if geo.pins:
            return ", ".join(p.name for p in geo.pins[:3])
        if geo.fallback_area:
            return geo.fallback_area
        if geo.city:
            return geo.city
    return fallback_city


# Forbidden abstraction/hype words — Nigerian commerce copy is specific and
# transactional; ungoverned, the model defaults to a Western DTC register that
# identifies nothing and asks for nothing ("Elevate your everyday").
_FORBIDDEN_COPY_WORDS = (
    "premium", "quality", "unmatched", "world-class", "trusted partner", "solutions",
    "elevate", "transform your", "unlock", "experience the difference",
    "limited time", "hurry now", "discover the difference",
)


def _register_rules_block(destination_type: str = DEFAULT_DESTINATION.value,
                          platform: str = "meta") -> str:
    """Nigerian commerce register (creative brief spec §5) — specific and
    transactional beats fluent and abstract, and it's also what performs under
    retrieval-driven delivery, since specificity is what tells the platform who
    the ad is for.

    The closing-ask EXAMPLES follow the brand's ad destination: "Message me to order"
    is only right when the tap opens WhatsApp, and an example is what the model
    actually imitates — leaving it fixed put a WhatsApp ask on website ads whose
    button said "Shop Now".

    `platform` only changes the OPENING line — everything below it (price honesty,
    the required closing ask, forbidden words, no manufactured urgency) is the same
    discipline regardless of which platform the ad runs on; TikTok doesn't need
    looser guardrails, just a different voice. Defaults to "meta" so every existing
    caller that hasn't been updated keeps this byte-identical."""
    _ex = copy_action_examples(coerce_type(destination_type))
    opening = (
        "REGISTER — write like a native TikTok creator's own caption, not a brand's "
        "ad: a hook in the first handful of words that would actually stop a scroll "
        "(a question, a bold claim, a relatable moment) — never open by naming the "
        "business or announcing an offer. Casual spoken Nigerian voice, short lines, "
        "reads like a real person posted it, not a poster:\n"
        if platform == "tiktok" else
        "REGISTER — write like a real Nigerian business owner texting a customer on "
        "WhatsApp, not a brand:\n"
    )
    return (
        opening +
        "- Name what it actually is (\"bags\", not \"accessories solutions\") — category "
        "words matter.\n"
        "- If a specific price or starting price is mentioned in the context below, "
        "state it plainly (e.g. \"₦12,000\", never \"12k\"). If no price was given, do "
        "NOT invent one.\n"
        f"- REQUIRED: the last sentence is a direct ask telling the reader to "
        f"{copy_action(coerce_type(destination_type))}. Never end without one.\n"
        f"  Write it in your own words for this business, in this register: "
        f"\"{_ex[0]}\", \"{_ex[1]}\". Not \"reach out today\" or \"get in touch "
        "to learn more\".\n"
        "  Match the verb to what this business actually sells — you order or buy a "
        "product, you book or join a service. \"Book\" on a shop reads wrong.\n"
        "- Never use: " + ", ".join(f'"{w}"' for w in _FORBIDDEN_COPY_WORDS) + ".\n"
        "- No manufactured urgency for an evergreen offer. No emoji spam (one is fine, "
        "three fire emoji reads as a flyer)."
    )


def _leakage_terms(geo_target: str, audience_segment: str, interest_category: str,
                    geo_pockets: Optional[list[str]] = None) -> list[str]:
    """The exact values that must never appear verbatim in generated copy — they are
    targeting parameters, not message content. The reader already matches them;
    restating one to someone who matches it is always wasted, and concatenating a
    geo-target with an audience label is the exact observed bug ('Lekki creatives').

    `geo_pockets` (Multi-Plan Audience Variants spec §8) — a selected variant's own
    named areas (e.g. "Yaba", "Victoria Island") are real targeting parameters in
    their own right, distinct from and often narrower than `geo_target` (the city) —
    live-confirmed leak: a variant's pockets were never checked here at all, so they
    leaked straight into copy even though the broader city was correctly protected."""
    terms = [t.strip() for t in (geo_target, audience_segment, interest_category) if t and t.strip()]
    terms += [p.strip() for p in (geo_pockets or []) if p and p.strip()]
    return terms


def _check_leakage(headline: str, primary_text: str, forbidden_terms: list[str]) -> list[str]:
    """Deterministic, cheap check — catches the whole class of leakage bugs without
    trusting the model's own restraint. Case-insensitive substring match against the
    combined copy; returns which specific terms leaked, if any."""
    combined = f"{headline} {primary_text}".lower()
    return [t for t in forbidden_terms if t.lower() in combined]


def _strip_leaked_terms(text: str, leaked: list[str]) -> str:
    """Last-resort correction if a regenerate still leaks (never ship it, never loop
    silently) — remove the exact phrase and tidy up double spaces/punctuation."""
    import re as _re
    for term in leaked:
        text = _re.sub(rf"\b{_re.escape(term)}\b", "", text, flags=_re.IGNORECASE)
    text = _re.sub(r"\s{2,}", " ", text).strip(" ,.-:")
    return text[:1].upper() + text[1:]


def _zone_a_block(geo_target: str, audience_segment: str, interest_category: str, goal: str,
                   geo_pockets: Optional[list[str]] = None) -> str:
    """Delivery context — labelled and passed so the model can write knowingly (e.g.
    'near you' makes sense because the reader is nearby), but explicitly barred from
    appearing in copy. Never omitted-by-silence: naming it AND prohibiting it beats
    just not mentioning it, per the creative brief spec's own reasoning.

    `geo_pockets` — a selected audience-plan variant's own named areas, distinct from
    (and often narrower than) `geo_target`; equally forbidden, see _leakage_terms."""
    geo_bit = f"the reader is already in/near {geo_target}" if geo_target else ""
    if geo_pockets:
        pockets_str = ", ".join(p for p in geo_pockets if p)
        geo_bit = (f"{geo_bit}, specifically: {pockets_str}" if geo_bit
                   else f"the reader is already in/near: {pockets_str}")
    bits = [geo_bit,
            f"the reader already matches this audience: {audience_segment}" if audience_segment else "",
            f"the reader is already interested in: {interest_category}" if interest_category else ""]
    bits = [b for b in bits if b]
    if not bits:
        return ""
    return (
        "DELIVERY CONTEXT (never write about this — the reader already matches it; "
        f"restating it is always wasted): {'; '.join(bits)}. Campaign goal: {goal}.\n"
    )


def _video_fit_fields_block() -> str:
    """Shared instructions for the video_recommended/video_recommendation_reason JSON
    fields — used by every copy-writing prompt (GENERATE and the image-matched path
    for upload/draft/recomposite) so the SHOULD-vs-CAN pushback (creative brief spec
    §6.2/§9) has a real signal regardless of which asset path the user picked, not
    just when Jane generated the image herself."""
    return (
        "- video_recommended: boolean. Set true whenever the business is a movement/"
        "performance/demonstration activity (dance, fitness classes, sports, cooking-"
        "in-action, live music) or depends on personal trust in the founder (coaching, "
        "therapy, consulting, medical/beauty procedures) where seeing the person move "
        "or speak on camera would clearly beat a static photo. Set false for businesses "
        "that are visually static (a shop, a static product) or for a 'search' "
        "behaviour, where the offer/price matters more than the visual. Examples: a "
        "Zumba instructor -> true. A life coach doing consultations -> true. A grocery "
        "store -> false. A phone repair shop -> false.\n"
        "- video_recommendation_reason: one short sentence why, ONLY if "
        "video_recommended is true; else empty string.\n"
    )


async def _call_ad_copy_model(prompt: str) -> Optional[dict]:
    """Shared model call for write_ad_copy — extracted so the leakage-check retry
    (§4 of the creative brief spec) can call it twice without duplicating the
    request/parse boilerplate. Returns None on any failure (caller falls back)."""
    try:
        client = openai.AsyncOpenAI(api_key=settings.openai_key_for("ads"))
        resp = await client.chat.completions.create(
            model=ai_models.SMALL,
            response_format={"type": "json_object"},
            messages=[{"role": "user", "content": prompt}],
            timeout=15,
        )
        return json.loads(resp.choices[0].message.content or "{}")
    except Exception as e:
        print(f"[Creative] copy error: {e}", flush=True)
        # Own independent OpenAI client (jane_ads_openai_key) — never routed
        # through AIService.py's out-of-credit alert like every other caller.
        if is_out_of_credit(e):
            from app.services.AIService import _alert_openai_out_of_credit
            await _alert_openai_out_of_credit(str(e))
        return None




async def retrieve_creative_corpus(db, budget_ngn: float, duration_days: int = 0,
                                   has_video: bool = False):
    """Corpus scoped to the creative stage. Best-effort: a corpus outage must not
    stop an ad being written (§9.1 — it informs, it does not generate)."""
    try:
        from . import constants as C
        from .entities import ConsumedBy, StrategyPlatform
        from .retrieval import (
            BudgetContext, BusinessProfile, RetrievalRequest, gap_record, retrieve,
        )
        from .store import MongoCoverageGapStore, MongoStrategyStore
        if not budget_ngn or budget_ngn <= 0:
            return None
        days = duration_days or C.DEFAULT_CAMPAIGN_DAYS
        daily = budget_ngn / (1 + C.VAT_RATE) / max(days, 1)
        tier = 1 if budget_ngn < 15_000 else 2 if budget_ngn < 50_000 else 3 if budget_ngn < 250_000 else 4
        req = RetrievalRequest(
            stage=ConsumedBy.CREATIVE_BRIEF,
            platforms=[StrategyPlatform.META],
            budget=BudgetContext(daily_spend_ngn=daily, budget_tier=tier),
            profile=BusinessProfile(has_video_asset=has_video),
        )
        res = retrieve(await MongoStrategyStore(db).fetch_approved(), req)
        if not res.records:
            await MongoCoverageGapStore(db).log_gap(gap_record(req))
        return res
    except Exception as e:                       # noqa: BLE001
        print(f"[creative] corpus retrieval skipped: {e}", flush=True)
        return None


def _corpus_rules(corpus) -> str:
    """Corpus findings for the creative stage (spec §10).

    Zone A is the hard line and it holds without exception: a retrieved record may
    shape the ANGLE, FORMAT and REGISTER of the ad, and must never introduce a
    targeting parameter into creative instruction. A tactic phrased around geography
    does not license geography in copy — service_area stays the only location field
    that may appear. §16.1 also applies: no performance figure a record carries may
    reach generated copy.
    """
    from .retrieval import corpus_directive
    return corpus_directive(
        corpus,
        applies_to=(
            "the ANGLE, FORMAT and REGISTER of the MESSAGE section only — which "
            "proof to lead with, which objection to answer, how polished to sound"
        ),
        forbid=(
            "anything in DELIVERY CONTEXT. Never introduce a location, audience "
            "label, or interest term into the copy because a finding mentions one, "
            "and never quote a percentage or performance multiple from a finding"
        ),
    )


async def write_ad_copy(business_name: str, category: str, goal: str = "messages",
                        description: str = "", brand_context: Optional[dict] = None,
                        city: str = "", behaviour: str = "", service_area: str = "",
                        audience_segment: str = "", who_its_for: str = "",
                        geo_pockets: Optional[list[str]] = None,
                        corpus: Optional["RetrievalResult"] = None,
                        destination_type: str = DEFAULT_DESTINATION.value,
                        platform: str = "meta") -> AdCopy:
    """Write a short headline, primary text, and an image prompt (used only for the
    GENERATE source). Voice-matched to the brand playbook when a profile exists, and
    visually grounded in the real city/area the campaign targets. Also does the
    creative-type reasoning (PRD §4.1): flags when a video would clearly serve this
    ad better than the photo we're about to generate — gpt-image-1 can't produce
    one, so this is a heads-up for the caller to offer an upload, not a capability.

    `platform` ("meta" | "tiktok", default "meta" — every existing caller that
    hasn't been updated keeps today's Meta/Instagram framing byte-for-byte). Before
    this, the prompt told the model it was writing a "Meta/Instagram ad" regardless
    of which platform the campaign actually launches on, so a TikTok campaign still
    got Meta-toned copy and a staged-photoshoot image brief — the platform decision
    made upstream by decision_engine.choose_platform never reached the creative
    step at all. See _register_rules_block for what actually changes.

    Two-zone brief (creative brief spec §2): DELIVERY CONTEXT (geo/audience — never
    written) is kept separate from MESSAGE (what the ad actually says), backed by a
    deterministic post-generation leakage check — live-confirmed bug: a campaign
    targeting Lekki for 'creative professionals' produced copy reading 'Lekki
    creatives', the targeting parameters written straight into the ad.

    `audience_segment`/`who_its_for` (Multi-Plan Audience Variants spec §8): when a
    client selected a specific audience-plan variant, its own segment/phrasing
    override the brand-level default below — a plan named 'people fitting out a new
    place' must drive Zone B here, not the brand's generic target_audience.
    `geo_pockets` — that same variant's own named areas (e.g. "Yaba", "Victoria
    Island"), distinct from and often narrower than `city` — live-confirmed leak:
    these were never covered by the leakage check at all until this parameter was
    added, so a variant's specific areas leaked into copy even though the broader
    city was correctly protected."""
    if not settings.jane_ads_openai_key:
        return AdCopy()
    bc = brand_context or {}
    brand_bits = _brand_copy_bits(bc)
    geo_target = city or bc.get("region", "")
    audience_segment = audience_segment or bc.get("target_audience", "")
    location_bit = _location_prompt_bit(geo_target, category)
    # NOTE: `category` is deliberately NOT passed as the Zone A interest-category term
    # here — it's what the business SELLS (Zone B's "sells" line names it on purpose,
    # per the register rule "name what it actually is"), not an ad-targeting interest
    # label. Conflating the two would make the leak check strip the business's own
    # product name out of otherwise-correct copy. No distinct interest_categories
    # signal is computed yet (out of scope this pass — see plan §2), so this stays "".
    zone_a = _zone_a_block(geo_target, audience_segment, "", goal, geo_pockets=geo_pockets)
    zone_b = (
        "MESSAGE (headline/primary_text come from THIS section only):\n"
        f"- sells: {category or 'local business'}{(' — ' + description) if description else ''}\n"
        + (f"- who_its_for (phrase it exactly like this, in the customer's own words): "
           f"{who_its_for}\n" if who_its_for else
           "- who_its_for: phrase how the customer would recognise themselves (e.g. "
           "\"if you run a small business...\") — never the audience label above\n")
        + (f"- service_area (mention this, not the delivery-context location above): "
           f"{service_area}\n" if service_area else "")
        + f"- the_action: {copy_action(coerce_type(destination_type))}\n"
    )
    ad_label = "TikTok" if platform == "tiktok" else "Google Search" if platform == "google" else "Meta/Instagram"
    # TikTok's own feed is dominated by phone-shot, unstaged footage — an obviously
    # art-directed brand photoshoot reads as an ad and gets scrolled past. Meta's
    # image brief stays exactly as it was (still additive-only per platform).
    image_style_bit = (
        " Lean toward a native, candid, phone-shot feel — a real moment caught in "
        "the middle of happening, not a staged studio photoshoot — the way a "
        "TikTok creator's own footage looks, never an obvious brand ad."
        if platform == "tiktok" else ""
    )
    prompt = (
        f"Write a {ad_label} ad for '{business_name or bc.get('brand_name') or 'a business'}' "
        f"(a {category or 'local business'}) whose goal is {goal}.{(' ' + brand_bits) if brand_bits else ''}\n"
        f"{zone_a}{zone_b}"
        f"{location_bit}\n"
        f"Context: {description or 'none'}\n"
        f"How customers find this business: {behaviour or 'unknown'}.\n"
        f"{_register_rules_block(destination_type, platform)}\n"
        f"{_corpus_rules(corpus)}"
        "Return JSON with:\n"
        "- headline: punchy, <= 5 words, no ALL CAPS, no emoji spam, from MESSAGE only\n"
        "- primary_text: 1–2 sentences in the brand voice above if given, following "
        "REGISTER, from MESSAGE only — never the DELIVERY CONTEXT above\n"
        "- image_prompt: a photorealistic scene for the creative image — real people/"
        "products/workspace fitting the business, in the brand's colours/setting, and "
        "visually consistent with the LOCATION above (its real architecture, light, "
        "street life, dress). Describe how the place LOOKS; never name it. Do NOT write "
        "any place name, area name, city, or neighbourhood into this prompt — those are "
        "DELIVERY CONTEXT and must never end up rendered as words in the picture (a "
        "live-confirmed bug painted the targeted areas onto a billboard in the image). "
        "Also no watermarks and no shop signage carrying the business name. Not an "
        f"illustration.{image_style_bit}\n"
        f"{_video_fit_fields_block()}"
        "Return ONLY the JSON."
    )
    d = await _call_ad_copy_model(prompt)
    if d is None:
        return AdCopy()
    copy = AdCopy(
        headline=str(d.get("headline", "")).strip(),
        primary_text=str(d.get("primary_text", "")).strip(),
        image_prompt=str(d.get("image_prompt", "")).strip(),
        video_recommended=bool(d.get("video_recommended")),
        video_recommendation_reason=str(d.get("video_recommendation_reason", "")).strip(),
    )
    leak_terms = _leakage_terms(geo_target, audience_segment, "", geo_pockets=geo_pockets)
    leaked = _check_leakage(copy.headline, copy.primary_text, leak_terms)
    if leaked:
        retry_prompt = (
            prompt + f"\n\nCORRECTION: your last attempt wrote {leaked!r} directly into the "
            "copy — that's DELIVERY CONTEXT, forbidden in the message. Rewrite headline and "
            "primary_text without it."
        )
        d2 = await _call_ad_copy_model(retry_prompt)
        if d2 is not None:
            copy.headline = str(d2.get("headline", "")).strip() or copy.headline
            copy.primary_text = str(d2.get("primary_text", "")).strip() or copy.primary_text
        leaked = _check_leakage(copy.headline, copy.primary_text, leak_terms)
        if leaked:
            # Never ship a known leak and never loop silently — strip and move on.
            copy.headline = _strip_leaked_terms(copy.headline, leaked)
            copy.primary_text = _strip_leaked_terms(copy.primary_text, leaked)
    # Brand Playbook hard rules, checked on what was actually written: words the
    # brand never uses (in any form) and statistics nobody gave the writer — an
    # invented "70% of businesses..." in a paid ad is the advertiser's liability.
    # One rewrite, same as captions get; if the model still breaks a rule the copy
    # is kept (a human reviews every ad plan before launch) and the miss is logged.
    from app.agents.social_media_manager.services import brand_brief

    def _copy_issues(headline: str, primary: str) -> list:
        return [i for i in brand_brief.audit(f"{headline}\n{primary}", bc, sources=prompt)
                if i["code"] in ("banned_word", "unverified_number")]

    issues = _copy_issues(copy.headline, copy.primary_text)
    if issues:
        d3 = await _call_ad_copy_model(
            prompt + "\n\nCORRECTION: your last attempt broke this brand's rules. Rewrite headline "
            "and primary_text with these fixes:\n" + "\n".join(f"- {i['fix']}" for i in issues)
        )
        if d3 is not None:
            headline = str(d3.get("headline", "")).strip()
            primary = str(d3.get("primary_text", "")).strip()
            if (headline and primary and not _check_leakage(headline, primary, leak_terms)
                    and len(_copy_issues(headline, primary)) < len(issues)):
                copy.headline, copy.primary_text = headline, primary
        still = _copy_issues(copy.headline, copy.primary_text)
        if still:
            print(f"[Creative] ad copy still breaks Playbook rules after retry: "
                  f"{[i['code'] + ':' + i['detail'] for i in still]}", flush=True)
    # "No emojis" can be guaranteed without a model.
    copy.headline = brand_brief.enforce(copy.headline, bc, append_cta=False)
    copy.primary_text = brand_brief.enforce(copy.primary_text, bc, append_cta=False)
    # image_prompt needs the SAME deterministic guarantee, not just the instruction
    # above. It becomes the content engine's seed_content, and that engine renders
    # text INTO the graphic (that's how organic posts look) — so a place name left
    # in here gets painted onto a billboard/sign in the picture even though the copy
    # itself is clean. Live-confirmed: an ad image showed "Ikeja. Surulere. Victoria
    # Island." as rendered text while headline/primary_text passed the check.
    image_leaked = _check_leakage(copy.image_prompt, "", leak_terms)
    if image_leaked:
        copy.image_prompt = _strip_leaked_terms(copy.image_prompt, image_leaked)
    return copy


async def write_shoot_script(business_name: str, category: str, goal: str,
                             video_recommendation_reason: str, description: str = "",
                             brand_context: Optional[dict] = None, filmed_by: str = "",
                             platform: str = "meta") -> ShootScript:
    """Path C (PRD §4.1): when a video was recommended over the (photo-only)
    AI generator, write a short, phone-filmable shoot script instead — no crew or
    equipment assumed. The business owner films it themselves; the footage is
    uploaded via the existing upload path and swapped into the pending plan via
    POST /meta/plan/{plan_id}/creative. Never raises — an empty script just means
    the user films freely instead. `platform` ("meta" | "tiktok", default "meta") only
    changes which platform the script says the ad is for."""
    if not settings.jane_ads_openai_key:
        return ShootScript()
    bc = brand_context or {}
    brand_bits = _brand_copy_bits(bc)
    prompt = (
        f"Write a short phone-filmable shoot script for a "
        f"{'TikTok' if platform == 'tiktok' else 'Meta/Instagram'} ad for "
        f"'{business_name or bc.get('brand_name') or 'a business'}' (a "
        f"{category or 'local business'}) whose goal is {goal}. Why video: "
        f"{video_recommendation_reason}.{(' ' + brand_bits) if brand_bits else ''}\n"
        f"What this ad promotes: {description or 'none'}\n"
        "If that names a specific product or offer, the script is about it — the brand "
        "details above only set tone and rules, never swap in a different product.\n"
        f"{filmed_by or 'The business owner will film this themselves.'} It is filmed on a "
        "phone — no crew, no equipment, no editing skill assumed. Write every direction "
        "for that person. Keep it to 3-5 short shots totalling 15-30 seconds.\n"
        "That text may also hold the ad's budget, duration and target areas. They are "
        "how the ad runs, not what the customer is told: never put them in the script, "
        "and only quote a price stated as the product's price. Don't invent ingredients, "
        "benefits or results that aren't stated.\n"
        "Return JSON with:\n"
        "- hook_line: the first ~2 seconds — what's said or shown to stop someone "
        "scrolling\n"
        "- shots: an array of 3-5 objects, each with: direction (what to film / how "
        "to frame it, in plain language a non-filmmaker can follow), say (what to "
        "say on camera — empty string if it's a silent b-roll shot), seconds (a "
        "realistic rough duration, integer)\n"
        "- caption_idea: one short on-screen text/caption idea, or empty string if "
        "none needed\n"
        "Return ONLY the JSON."
    )
    try:
        client = openai.AsyncOpenAI(api_key=settings.openai_key_for("ads"))
        resp = await client.chat.completions.create(
            model=ai_models.SMALL,
            response_format={"type": "json_object"},
            messages=[{"role": "user", "content": prompt}],
            timeout=15,
        )
        d = json.loads(resp.choices[0].message.content or "{}")
        shots = [
            ShootShot(
                direction=str(s.get("direction", "")).strip(),
                say=str(s.get("say", "")).strip(),
                seconds=int(s.get("seconds") or 5),
            )
            for s in (d.get("shots") or []) if isinstance(s, dict)
        ]
        return ShootScript(
            hook_line=str(d.get("hook_line", "")).strip(),
            shots=shots,
            caption_idea=str(d.get("caption_idea", "")).strip(),
        )
    except Exception as e:
        print(f"[Creative] shoot script error: {e}", flush=True)
        # Own independent OpenAI client (jane_ads_openai_key) — never routed
        # through AIService.py's out-of-credit alert like every other caller.
        if is_out_of_credit(e):
            from app.services.AIService import _alert_openai_out_of_credit
            await _alert_openai_out_of_credit(str(e))
        return ShootScript()


# ── Source 1: GENERATE — brand data, direct controlled image call ────────────

def s3_upload_signature(public_id: str, ext: str = "mp4") -> Optional[dict]:
    """A presigned S3 PUT URL for one upload into the uri-ads folder — used
    server-side and handed to the browser so a large video goes straight to S3
    instead of through us."""
    from app.utils.s3_upload import presigned_put_url
    try:
        return presigned_put_url("uri-ads", public_id, ext=ext)
    except Exception as e:
        print(f"[Creative] presigned PUT error: {e}", flush=True)
        return None


async def _upload_bytes_to_cloudinary(
    file_bytes: bytes, public_id: str,
    resource_type: str = "image", ext: str = "png", content_type: str = "image/png",
) -> Optional[str]:
    """Upload to S3 under uri-ads/. Works for both images (GENERATE's gpt-image-1
    stills) and videos (a user's own uploaded ad video) — name kept for its two
    existing call sites, same drop-in-replacement convention established across the
    rest of this migration (ext/content_type are unused now; S3 sniffs its own
    extension from the bytes)."""
    from app.utils.s3_upload import upload_bytes
    try:
        return await upload_bytes(file_bytes, folder="uri-ads", resource_type=resource_type, public_id=public_id)
    except Exception as e:
        print(f"[Creative] S3 upload error: {e}", flush=True)
        return None


def _as_ad_content(image_prompt: str, brand_context: Optional[dict] = None) -> str:
    """Build the final image-generation prompt: the scene, woven with real brand data
    (colours/industry/region/voice from the SAME playbook normal posts use), with a
    hard, literal instruction against on-image text — never delegated to a pipeline
    that might override it with its own poster-vs-photo judgment."""
    bc = brand_context or {}
    brand_bits = _brand_prompt_bits(bc)
    return (
        f"{image_prompt.strip()}"
        f"{(' Reflect this brand: ' + brand_bits) if brand_bits else ''}"
        f"{_brand_color_directive(bc)}"
        f"{_logo_reserve_directive(bc)} "
        "Photorealistic, natural lighting, shallow depth of field, vertical 9:16. "
        "This is a paid ad photograph — NOT a poster, NOT a graphic design template. "
        "Absolutely no text, words, letters, headlines, captions, watermarks, logos, "
        "or UI rendered anywhere in the image — this includes storefront signs, shop "
        "name boards, street signs, or any readable writing on buildings/objects in "
        "the background. If depicting a storefront, show it WITHOUT a sign or with a "
        "blank/unreadable sign. The ad's headline and button are separate fields the "
        "ad platform overlays afterward. Real photo, not an illustration, cartoon, or "
        "3D render."
    )


async def generate_ad_image(content: str, brand_context: Optional[dict] = None,
                            seed: str = "", reference_image: Optional[str] = None,
                            platform: str = "meta") -> Optional[str]:
    """Generate the ad image using the SAME content engine normal posts use
    (ImageContentService._generate_platform_image) — richer, on-brand visuals than a bare
    gpt-image-1 call, which is what the ad flow wanted (Jane's own images weren't good
    enough). Rendered 9:16 (story) for ad placements, with the brand playbook applied by
    the engine (colours, fonts, logo). Returns a hosted URL, or None on failure.

    `content` is the theme/message the image should convey; `seed` is an optional scene
    hint. The engine may render brand text into the graphic (that's how organic content
    looks) — the ad's headline/primary_text are still separate fields the platform overlays.

    `reference_image` (creative brief spec §7.2, RECOMPOSITE path) — when given a real
    product photo URL, the engine's existing background-removal → forensic product
    analysis → preservation pipeline keeps the product exact and regenerates only the
    scene around it. This is the SAME parameter/pipeline the organic content engine
    already uses for its own recompositing; not new image-generation work, just reuse.

    `platform` ("meta" | "tiktok", matching write_ad_copy's own values) — the content
    engine has its own "tiktok" preset (ImageContentService); was unconditionally
    labeled "instagram" regardless of the ad's actual destination until this fix
    (confirmed live 2026-10-19), which only mattered cosmetically since image_type
    "story" already forces the right 9:16 shape either way, but a TikTok ad's image
    deserves the TikTok preset, not an Instagram one, on principle."""
    if not (content or "").strip():
        return None
    bc = brand_context or {}
    try:
        from app.agents.social_media_manager.services.image_content_service import ImageContentService
        result = await ImageContentService._generate_platform_image(
            platform="tiktok" if platform == "tiktok" else "instagram",
            content=content,
            seed_content=seed or content,
            brand_context=bc,
            reference_image=reference_image,
            image_type="story",
        )
        if not result.get("status"):
            print(f"[Creative] content-engine image failed: {result.get('error')}", flush=True)
            return None
        image_url = (result.get("responseData") or {}).get("image_url")
        # The content engine returns a raw base64 data: URL, not a hosted one (confirmed
        # live: it's what caused Meta's ad-creative creation to fail with a generic,
        # unhelpful "code=1, unknown error" — Meta's crawler can't fetch a data URI as a
        # picture). Every OTHER caller of this same engine uploads to Cloudinary first;
        # this one didn't. Mirror that here so ads always get a real hosted URL.
        if image_url and image_url.startswith("data:"):
            from app.utils.s3_upload import upload_base64
            try:
                image_url = await upload_base64(image_url, folder="uri-social/jane-ads")
            except Exception as e:
                print(f"[Creative] Upload failed, cannot use for a Meta ad: {e}", flush=True)
                return None
        return image_url
    except Exception as e:
        print(f"[Creative] image error: {e}", flush=True)
        return None


async def describe_ad_image(image_url: str) -> str:
    """One-sentence description of what a generated/uploaded image actually shows, via a
    vision model — so the caption written afterward references the real visual instead of
    being written blind. Best-effort; '' on any failure."""
    if not settings.jane_ads_openai_key or not (image_url or "").strip():
        return ""
    try:
        client = openai.AsyncOpenAI(api_key=settings.openai_key_for("ads"))
        resp = await client.chat.completions.create(
            model=ai_models.SMALL,
            messages=[{"role": "user", "content": [
                {"type": "text", "text": (
                    "Describe what this image shows in ONE concrete sentence — subject, "
                    "setting, mood, and any visible text. This will be used to write a "
                    "matching ad caption.")},
                {"type": "image_url", "image_url": {"url": image_url}},
            ]}],
            timeout=20,
        )
        return (resp.choices[0].message.content or "").strip()
    except Exception as e:
        print(f"[Creative] image describe error: {e}", flush=True)
        # Own independent OpenAI client (jane_ads_openai_key) — never routed
        # through AIService.py's out-of-credit alert like every other caller.
        if is_out_of_credit(e):
            from app.services.AIService import _alert_openai_out_of_credit
            await _alert_openai_out_of_credit(str(e))
        return ""


async def write_ad_copy_for_image(image_summary: str, business_name: str, category: str,
                                  goal: str = "messages", description: str = "",
                                  brand_context: Optional[dict] = None, city: str = "",
                                  service_area: str = "", audience_segment: str = "",
                                  who_its_for: str = "",
                                  geo_pockets: Optional[list[str]] = None,
                                  corpus: Optional["RetrievalResult"] = None,
                                  destination_type: str = DEFAULT_DESTINATION.value,
                                  platform: str = "meta") -> AdCopy:
    """Write the headline + primary text to MATCH a specific image (its vision description),
    so the caption references what's actually on screen instead of a generic line. Returns
    an AdCopy with only headline + primary_text set.

    Same two-zone/leakage-check treatment as write_ad_copy (creative brief spec §2-4) —
    this path (upload/draft/recomposite) has the identical leakage risk since it also
    has geo/audience context available. `audience_segment`/`who_its_for`/`geo_pockets`
    — see write_ad_copy's docstring (Multi-Plan Audience Variants spec §8).

    `platform` — see write_ad_copy's docstring; defaults to "meta" for the same
    byte-identical-unless-updated reason."""
    if not settings.jane_ads_openai_key or not image_summary.strip():
        return AdCopy()
    bc = brand_context or {}
    brand_bits = _brand_copy_bits(bc)
    geo_target = city or bc.get("region", "")
    audience_segment = audience_segment or bc.get("target_audience", "")
    # NOTE: `category` is deliberately NOT passed as the Zone A interest-category term
    # here — it's what the business SELLS (Zone B's "sells" line names it on purpose,
    # per the register rule "name what it actually is"), not an ad-targeting interest
    # label. Conflating the two would make the leak check strip the business's own
    # product name out of otherwise-correct copy. No distinct interest_categories
    # signal is computed yet (out of scope this pass — see plan §2), so this stays "".
    zone_a = _zone_a_block(geo_target, audience_segment, "", goal, geo_pockets=geo_pockets)
    zone_b = (
        "MESSAGE (headline/primary_text come from THIS section only):\n"
        f"- sells: {category or 'local business'}{(' — ' + description) if description else ''}\n"
        + (f"- who_its_for (phrase it exactly like this, in the customer's own words): "
           f"{who_its_for}\n" if who_its_for else
           "- who_its_for: phrase how the customer would recognise themselves — never "
           "the audience label above\n")
        + (f"- service_area (mention this, not the delivery-context location above): "
           f"{service_area}\n" if service_area else "")
        + f"- the_action: {copy_action(coerce_type(destination_type))}\n"
    )
    ad_label = "TikTok" if platform == "tiktok" else "Meta/Instagram"
    prompt = (
        f"Write the copy for a {ad_label} ad for "
        f"'{business_name or bc.get('brand_name') or 'a business'}' (a "
        f"{category or 'local business'}) whose goal is {goal}.{(' ' + brand_bits) if brand_bits else ''}\n"
        f"{zone_a}{zone_b}"
        f"The ad's IMAGE shows: {image_summary}.\n"
        f"Context: {description or 'none'}\n"
        f"{_register_rules_block(destination_type, platform)}\n"
        f"{_corpus_rules(corpus)}"
        "Write copy that clearly connects to what's in the image above — the headline and "
        "body should feel like they belong with that visual, not generic.\n"
        "Return JSON with:\n"
        "- headline: punchy, <= 5 words, no ALL CAPS, no emoji spam, from MESSAGE only\n"
        "- primary_text: 1–2 sentences in the brand voice above if given, following "
        "REGISTER, referencing what the image shows — from MESSAGE only, never the "
        "DELIVERY CONTEXT above\n"
        f"{_video_fit_fields_block()}"
        "Return ONLY the JSON."
    )
    d = await _call_ad_copy_model(prompt)
    if d is None:
        return AdCopy()
    copy = AdCopy(
        headline=str(d.get("headline", "")).strip(),
        primary_text=str(d.get("primary_text", "")).strip(),
        video_recommended=bool(d.get("video_recommended")),
        video_recommendation_reason=str(d.get("video_recommendation_reason", "")).strip(),
    )
    leak_terms = _leakage_terms(geo_target, audience_segment, "", geo_pockets=geo_pockets)
    leaked = _check_leakage(copy.headline, copy.primary_text, leak_terms)
    if leaked:
        retry_prompt = (
            prompt + f"\n\nCORRECTION: your last attempt wrote {leaked!r} directly into the "
            "copy — that's DELIVERY CONTEXT, forbidden in the message. Rewrite without it."
        )
        d2 = await _call_ad_copy_model(retry_prompt)
        if d2 is not None:
            copy.headline = str(d2.get("headline", "")).strip() or copy.headline
            copy.primary_text = str(d2.get("primary_text", "")).strip() or copy.primary_text
        leaked = _check_leakage(copy.headline, copy.primary_text, leak_terms)
        if leaked:
            copy.headline = _strip_leaked_terms(copy.headline, leaked)
            copy.primary_text = _strip_leaked_terms(copy.primary_text, leaked)
    return copy


# ── Source 3: DRAFT — reuse an existing content draft ─────────────────────────

def _draft_to_summary(doc: dict) -> dict:
    """Pure projection of a content_drafts document → the fields the ad picker needs.
    Keeps the Mongo query thin and this mapping unit-testable."""
    return {
        "draft_id": doc.get("id") or doc.get("draft_id", ""),
        "platform": doc.get("platform", ""),
        "content": (doc.get("content") or "")[:200],
        "image_url": doc.get("image_url", ""),
        "created_at": str(doc.get("created_at", "")),
    }


async def list_recent_drafts(user_id: str, db, brand_id: Optional[str] = None, limit: int = 10) -> list[dict]:
    """List the user's recent drafts that have an image — so they can pick one they
    already liked instead of generating something new."""
    if not user_id or db is None:
        return []
    query: dict[str, Any] = {"user_id": user_id, "has_image": True, "image_url": {"$ne": ""}}
    if brand_id:
        query["brand_id"] = brand_id
    try:
        cursor = db["content_drafts"].find(
            query,
            {"_id": 0, "id": 1, "platform": 1, "content": 1, "image_url": 1, "created_at": 1},
        ).sort("created_at", -1).limit(limit)
        docs = await cursor.to_list(length=limit)
        return [_draft_to_summary(d) for d in docs]
    except Exception as e:
        print(f"[Creative] list drafts error: {e}", flush=True)
        return []


async def get_draft_image(draft_id: str, user_id: str, db) -> Optional[dict]:
    """Fetch one draft by id (scoped to the user) for the DRAFT source."""
    if not draft_id or db is None:
        return None
    doc = await db["content_drafts"].find_one(
        {"$or": [{"id": draft_id}, {"draft_id": draft_id}], "user_id": user_id},
        {"_id": 0, "id": 1, "platform": 1, "content": 1, "image_url": 1},
    )
    return _draft_to_summary(doc) if doc else None


# ── Assemble (pure) ───────────────────────────────────────────────────────────

_VIDEO_EXTENSIONS = (".mp4", ".mov", ".webm", ".m4v")


def _looks_like_video(url: str) -> bool:
    """Best-effort detection from the URL extension — used when the caller doesn't
    already know the media type (e.g. a content draft, where it's rare but possible)."""
    return url.lower().split("?")[0].endswith(_VIDEO_EXTENSIONS)


def assemble_creative(copy: AdCopy, image_url: Optional[str],
                      source: CreativeSource = CreativeSource.GENERATE,
                      is_video: Optional[bool] = None,
                      service_area: str = "",
                      destination_type: str = DEFAULT_DESTINATION.value,
                      destination_cta: str = "") -> AdCreative:
    """Combine copy + media into a submittable creative. The CTA matches the brand's
    ad destination (`destination_type` — WhatsApp unless they chose their website or
    Instagram DMs), so the button never promises somewhere the tap doesn't go; `generated` is False when there's no media (copy-only fallback).
    `is_video` should be passed explicitly when the caller already knows the media
    type (e.g. from the upload's content-type); otherwise it's guessed from the URL.
    The video recommendation applies to ANY source whose media isn't already a video
    (creative brief spec §6.2/§9 pushback reconciliation) — a static upload/draft/
    recomposite that Jane judges would clearly work better as video gets the same
    heads-up as GENERATE, since the SHOULD (video would serve better) vs CAN (the
    user brought a photo) tension applies just as much there.

    Attribute tagging (creative brief spec §11) computed here, cheaply, from the
    final copy — never model-generated, so it's trustworthy for later analysis."""
    url = image_url or ""
    resolved_is_video = is_video if is_video is not None else _looks_like_video(url)
    combined = f"{copy.headline} {copy.primary_text}"
    return AdCreative(
        image_url=url,
        is_video=resolved_is_video,
        headline=copy.headline,
        primary_text=copy.primary_text,
        cta=cta_label(coerce_type(destination_type), destination_cta),
        source=source,
        generated=bool(url),
        video_recommendation=copy.video_recommendation_reason if (
            copy.video_recommended and not resolved_is_video
        ) else "",
        asset_path=source,
        shows_price="₦" in combined,
        shows_service_area=bool(service_area) and service_area.lower() in combined.lower(),
        copy_length=len(combined),
    )


async def search_ad_creative(
    business_name: str, category: str, goal: str = "messages", description: str = "",
    user_id: str = "", db=None, brand_id: Optional[str] = None, city: str = "",
    behaviour: str = "", service_area: str = "", audience_segment: str = "", who_its_for: str = "",
    geo_pockets: Optional[list[str]] = None, destination_type: str = DEFAULT_DESTINATION.value,
    destination_cta: str = "",
) -> AdCreative:
    """The creative for a Google SEARCH ad: Jane's headline and description,
    voice-matched to the Brand Playbook like every other ad — and no image,
    because a search ad is text. Nothing is generated, so it costs no content
    credit. The adapter turns this into the 3+ headlines and 2+ descriptions
    Google requires (adapters/google.rsa_assets)."""
    brand_context = await get_brand_context(user_id, db, brand_id) if db is not None and user_id else {}
    copy = await write_ad_copy(business_name, category, goal, description, brand_context,
                               city, behaviour, service_area, audience_segment, who_its_for,
                               geo_pockets=geo_pockets, destination_type=destination_type, platform="google")
    ad = assemble_creative(copy, "", source=CreativeSource.GENERATE, is_video=False,
                           service_area=service_area, destination_type=destination_type,
                           destination_cta=destination_cta)
    ad.video_recommendation = ""    # "a video would work better" means nothing for a text ad
    return ad


# ── The three entry points ────────────────────────────────────────────────────

def use_format_library(platform: str, image_layout: str = "", vsg01_format_id: Optional[str] = None) -> bool:
    """Whether VSG-01's drawn formats go first. Off when the flag is off, on TikTok (square-only
    library), and when the ad asks for a layout of its own unless the owner picked a format."""
    if not settings.JANE_ADS_VSG01_ENABLED or platform == "tiktok":
        return False
    return bool(vsg01_format_id) or not image_layout


async def generate_ad_creative(
    business_name: str, category: str, goal: str = "messages", description: str = "",
    user_id: str = "", db=None, brand_id: Optional[str] = None, city: str = "",
    behaviour: str = "", service_area: str = "", audience_segment: str = "",
    who_its_for: str = "", geo_pockets: Optional[list[str]] = None,
    budget_ngn: float = 0.0, destination_type: str = DEFAULT_DESTINATION.value,
    destination_cta: str = "", vsg01_format_id: Optional[str] = None,
    platform: str = "meta", exclude_format_ids: Optional[list[str]] = None,
    image_layout: str = "",
) -> AdCreative:
    """SOURCE 1 (default) — Jane writes the copy and generates the image herself,
    using the brand playbook's colours/voice/region/industry, grounded in `city` (the
    campaign's geo target, e.g. from the decision engine's geo pins) so the scene
    reflects the real place, not a generic global look. `behaviour` (search/discover/
    mixed, from the decision engine) informs the creative-type reasoning (PRD §4.1) —
    see write_ad_copy. `service_area` (creative brief spec §4, from service_area_from_geo)
    is the ONLY location string allowed to reach the copy itself — `city` stays targeting
    context. `audience_segment`/`who_its_for` (Multi-Plan Audience Variants spec §8) —
    when a client selected a specific audience-plan variant, its segment/phrasing
    override the brand's generic target_audience for this one campaign. For "use my
    own photo", see SOURCE 2 (creative_from_upload) — a distinct source, not a
    reference nudge on generation. Never raises — falls back to copy-only if image
    generation fails.

    `platform` ("meta" | "tiktok") — see write_ad_copy's docstring. Threaded through
    to both the copy call below and the vision-matched rewrite further down, so a
    TikTok campaign gets TikTok-toned copy end to end, not just on the first pass."""
    brand_context = await get_brand_context(user_id, db, brand_id) if user_id else {}
    # `db is not None`, never `if db`: Motor's Database raises NotImplementedError on
    # truth-value testing, and in a conditional expression that fires while evaluating
    # the argument — outside retrieve_creative_corpus's own try/except — so it surfaced
    # as an unhandled 500 on the build endpoint.
    corpus = (
        await retrieve_creative_corpus(db, budget_ngn or 0, has_video=False)
        if db is not None else None
    )
    copy = await write_ad_copy(business_name, category, goal, description, brand_context,
                               city, behaviour, service_area, audience_segment, who_its_for,
                               geo_pockets=geo_pockets, corpus=corpus,
                               destination_type=destination_type, platform=platform)

    # VSG-01 v3 (§6-9, step 10) — try a corpus-selected, composited ad format
    # (Us vs Them / Borrowed Interface / Problem-Solution today; see
    # vsg01_orchestrator.py's own docstring for why only these three) before
    # falling back to the single generic image every GENERATE ad used to get
    # unconditionally. None at any point (no format retrieved, an LLM content
    # call failed, a build failed its own legibility/skin-tone check, the
    # render itself failed) means "fall through to the existing generic path
    # below, unchanged" — this can only ever add a better creative, never
    # remove the one that already worked.
    #
    # Gated OFF by default (JANE_ADS_VSG01_ENABLED). These formats are DRAWN
    # typographic layouts, not generated imagery, and the drawn output was reported
    # as markedly worse-looking than what the content engine produces — so ads take
    # the generate_ad_image() path below unless the flag is set. Nothing here is
    # removed; flipping the flag restores the format library in front.
    vsg01_result = None
    image_url = None
    # VSG-01's format library is Meta-shaped (1080x1080 square — see
    # vsg01_orchestrator.py's own _CANVAS_SIZE comment) with zero TikTok
    # awareness anywhere in that module. Never attempt it for a TikTok-bound
    # campaign, regardless of the flag, until it has real vertical/TikTok
    # format support — confirmed live 2026-10-19: nothing here previously
    # checked platform at all.
    # An ad made for a specific layout (one of several being tested, or a version of a competitor's
    # ad) keeps that layout: the format library ranked the same format first every time, so every
    # "different" version came out as the same before/after comparison (staging, 2026-11-15).
    # A format the owner picked themselves (vsg01_format_id) still wins.
    if db is not None and use_format_library(platform, image_layout, vsg01_format_id):
        from .vsg01_orchestrator import select_and_render_vsg01_creative
        vsg01_result = await select_and_render_vsg01_creative(
            db, business_name, category, description, brand_context,
            forced_format_id=vsg01_format_id, exclude_format_ids=exclude_format_ids,
            destination_type=destination_type, destination_cta=destination_cta, brand_id=brand_id,
        )
        if vsg01_result is not None:
            image_url = await _upload_bytes_to_cloudinary(
                vsg01_result["png_bytes"], f"vsg01-{uuid.uuid4().hex[:12]}",
            )
            if image_url is None:
                print("[Creative] VSG-01 render succeeded but Cloudinary upload failed, "
                      "falling back to generic generation", flush=True)
                vsg01_result = None

    if vsg01_result is None:
        # Image via the SAME content engine normal posts use (better visuals). Seed it with
        # the scene idea; content conveys the theme/message so the graphic is on-topic.
        content_for_image = copy.primary_text or copy.image_prompt or f"{business_name} — {description or category}"
        # The image must say the same thing the button does. Live-observed: a click-to-
        # WhatsApp ad whose creative read "Visit our website" while the copy said "message
        # me to order" — two different destinations on one ad. So the image's CTA comes
        # from the brand's real ad destination, not the brand playbook's generic one.
        image_brand_context = {**(brand_context or {}),
                               "override_cta": image_cta(coerce_type(destination_type))}
        # When no format rendered, the layout has to reach the picture directly: the copy
        # writer's scene idea alone comes back the same structure every time.
        seed = f"{image_layout} Scene: {copy.image_prompt}" if image_layout else copy.image_prompt
        image_url = await generate_ad_image(content_for_image, image_brand_context, seed=seed, platform=platform)
        # Caption LAST, matched to the actual generated image (vision) so it references the
        # real visual instead of a generic line ("caption doesn't add up"). Falls back to the
        # original copy if the vision pass fails. Skipped for a VSG-01 render above — that
        # image already IS the message (a comparison table, a chat exchange); a vision
        # description of its own composited text would just restate the layout back into
        # headline/primary_text, not add anything write_ad_copy's corpus-aware pass didn't.
        if image_url:
            summary = await describe_ad_image(image_url)
            if summary:
                # Same corpus as write_ad_copy above: this call OVERWRITES headline and
                # primary_text, so without it the corpus shapes copy that is then discarded
                # — which is exactly why the first live test showed no change in the ad.
                matched = await write_ad_copy_for_image(
                    summary, business_name, category, goal, description, brand_context, city,
                    service_area, audience_segment, who_its_for, geo_pockets=geo_pockets,
                    corpus=corpus, destination_type=destination_type, platform=platform,
                )
                if matched.headline:
                    copy.headline = matched.headline
                if matched.primary_text:
                    copy.primary_text = matched.primary_text

    ad = assemble_creative(copy, image_url, source=CreativeSource.GENERATE, service_area=service_area,
                           destination_type=destination_type, destination_cta=destination_cta)
    if vsg01_result is not None:
        ad.vsg01_format_id = vsg01_result["format_id"]
        ad.vsg01_format_attributes = vsg01_result["attributes"]
    if corpus is not None:
        from .models import StrategyCitation
        ad.corpus_coverage = corpus.coverage
        ad.corpus_citations = [
            StrategyCitation(record_id=r.strategy_id, version=r.version,
                             stage="creative_brief",
                             score=corpus.scores.get(r.strategy_id, 0.0))
            for r in corpus.records
        ]
    return ad


async def creative_from_upload(
    business_name: str, category: str, image_url: str, goal: str = "messages",
    description: str = "", user_id: str = "", db=None, brand_id: Optional[str] = None,
    is_video: Optional[bool] = None, city: str = "", service_area: str = "",
    audience_segment: str = "", who_its_for: str = "", geo_pockets: Optional[list[str]] = None,
    destination_type: str = DEFAULT_DESTINATION.value, destination_cta: str = "",
    asset_attestation: Optional[str] = None, vsg01_format_id: Optional[str] = None,
    day30_photo_url: Optional[str] = None, platform: str = "meta",
) -> AdCreative:
    """SOURCE 2 — the user's own uploaded photo OR video (uploaded via
    /jane-ads/creative/upload, or the existing /upload-user-content flow) becomes
    the creative directly; Jane still writes fresh copy to match it. No location
    grounding needed for the IMAGE — the media IS the real place already — but the
    copy still needs `service_area`/`city` for the same leakage-check treatment as
    every other path. `audience_segment`/`who_its_for`/`geo_pockets` — see
    write_ad_copy's docstring (Multi-Plan Audience Variants spec §8). `platform` —
    see write_ad_copy's docstring; the image is the user's own either way, only the
    copy's voice changes.

    `asset_attestation` ("product_photo" | "real_customer_photo" | None) — the
    user's own confirmation of what this photo genuinely shows, collected once
    at upload time. None (the default, and the only option for a plain upload
    the user didn't tag) means exactly what it always meant: use the photo
    as-is, no VSG-01 format-selection attempt — a format like Review Card or
    Text on a Face must never surface for a photo nobody has actually
    confirmed is real (VSG-01 §1.2)."""
    brand_context = await get_brand_context(user_id, db, brand_id) if user_id else {}

    # VSG-01 v3 (§6-10) — only attempted when the photo has a real attestation
    # and isn't a video (the format library only composites still images).
    # None at any point (no eligible format, no genuine quote to pair with a
    # photo-based format, a build/legibility failure) falls through to using
    # the raw upload exactly as this function already did.
    vsg01_result = None
    final_image_url = image_url
    # VSG-01's format library is Meta-shaped with zero TikTok awareness — see
    # generate_ad_creative's matching guard above. This path wasn't even behind
    # settings.JANE_ADS_VSG01_ENABLED, so it was live for any attested upload
    # regardless of platform until this check — confirmed live 2026-10-19.
    if db is not None and not is_video and asset_attestation and platform != "tiktok":
        from .vsg01_orchestrator import select_and_render_vsg01_creative
        vsg01_result = await select_and_render_vsg01_creative(
            db, business_name, category, description, brand_context,
            photo_url=image_url, photo_attestation=asset_attestation,
            forced_format_id=vsg01_format_id, day30_photo_url=day30_photo_url,
            destination_type=destination_type, destination_cta=destination_cta, brand_id=brand_id,
        )
        if vsg01_result is not None:
            uploaded = await _upload_bytes_to_cloudinary(
                vsg01_result["png_bytes"], f"vsg01-{uuid.uuid4().hex[:12]}",
            )
            if uploaded is None:
                print("[Creative] VSG-01 render succeeded but Cloudinary upload failed, "
                      "using the raw upload instead", flush=True)
                vsg01_result = None
            else:
                final_image_url = uploaded

    # Caption matched to what the uploaded photo actually shows (skip for video — no still
    # to describe), so the copy references the real visual. Also skipped for a VSG-01
    # render — that image already IS the message (a review card, a labelled face) — see
    # generate_ad_creative's identical note for why a vision re-match adds nothing there.
    summary = "" if (is_video or vsg01_result is not None) else await describe_ad_image(image_url)
    if summary:
        copy = await write_ad_copy_for_image(
            summary, business_name, category, goal, description, brand_context, city,
            service_area, audience_segment, who_its_for, geo_pockets=geo_pockets,
            destination_type=destination_type, platform=platform,
        )
    else:
        copy = await write_ad_copy(business_name, category, goal, description, brand_context, city,
                                   service_area=service_area, audience_segment=audience_segment,
                                   who_its_for=who_its_for, geo_pockets=geo_pockets,
                                   destination_type=destination_type, platform=platform)
    ad = assemble_creative(copy, final_image_url, source=CreativeSource.UPLOAD, is_video=is_video,
                           service_area=service_area, destination_type=destination_type,
                           destination_cta=destination_cta)
    if vsg01_result is not None:
        ad.vsg01_format_id = vsg01_result["format_id"]
        ad.vsg01_format_attributes = vsg01_result["attributes"]
    return ad


async def creative_from_draft(
    business_name: str, category: str, draft_id: str, user_id: str, db,
    goal: str = "messages", brand_id: Optional[str] = None, city: str = "", service_area: str = "",
    audience_segment: str = "", who_its_for: str = "", geo_pockets: Optional[list[str]] = None,
    destination_type: str = DEFAULT_DESTINATION.value, destination_cta: str = "",
    platform: str = "meta",
) -> Optional[AdCreative]:
    """SOURCE 3 — reuse a content draft the user already generated and liked.
    Returns None if the draft can't be found (caller should 404). `platform` — see
    write_ad_copy's docstring."""
    draft = await get_draft_image(draft_id, user_id, db)
    if draft is None or not draft["image_url"]:
        return None
    brand_context = await get_brand_context(user_id, db, brand_id)
    # Caption matched to what the chosen draft image shows, falling back to the draft's
    # own text if the vision pass fails.
    summary = await describe_ad_image(draft["image_url"]) or draft["content"]
    copy = await write_ad_copy_for_image(
        summary, business_name, category, goal, draft["content"], brand_context, city,
        service_area, audience_segment, who_its_for, geo_pockets=geo_pockets,
        destination_type=destination_type, platform=platform,
    )
    return assemble_creative(copy, draft["image_url"], source=CreativeSource.DRAFT,
                             service_area=service_area, destination_type=destination_type,
                             destination_cta=destination_cta)


async def creative_from_recomposite(
    business_name: str, category: str, reference_image_url: str, goal: str = "messages",
    description: str = "", user_id: str = "", db=None, brand_id: Optional[str] = None,
    city: str = "", service_area: str = "", audience_segment: str = "", who_its_for: str = "",
    geo_pockets: Optional[list[str]] = None, destination_type: str = DEFAULT_DESTINATION.value,
    destination_cta: str = "", asset_attestation: Optional[str] = None,
    vsg01_format_id: Optional[str] = None, platform: str = "meta",
) -> AdCreative:
    """SOURCE 4 — the user's own real product photo, recomposited: background
    cleaned/replaced, the product itself preserved exactly (creative brief spec §7,
    product truthfulness rule — a physical good the customer will receive is never
    regenerated from text). Reuses the SAME pipeline the organic content engine
    already has for this (`ImageContentService._generate_platform_image` with a
    `reference_image` — background removal → forensic product analysis →
    preservation block, confirmed already built and battle-tested); this is new
    wiring, not a new image-generation capability.

    `asset_attestation` — see creative_from_upload's docstring. Recomposite's
    already-clean, background-processed cutout is also what makes VSG-01's
    Starter Pack format buildable here specifically (never from a plain
    upload — see vsg01_orchestrator.py's own note on why). `platform` — see
    write_ad_copy's docstring."""
    brand_context = await get_brand_context(user_id, db, brand_id) if user_id else {}
    content_for_image = f"{business_name or category} — {description or category}"

    vsg01_result = None
    final_image = None
    # VSG-01's format library is Meta-shaped with zero TikTok awareness — see
    # generate_ad_creative's matching guard above.
    if db is not None and asset_attestation and platform != "tiktok":
        from .vsg01_orchestrator import select_and_render_vsg01_creative
        # A style gets the owner's REAL product photo (each one cuts it out / frames it itself). It used
        # to get the recomposited ad below, a whole ad with its own words, which then showed up as the
        # "product" inside Starter Pack's grid.
        vsg01_result = await select_and_render_vsg01_creative(
            db, business_name, category, description, brand_context,
            photo_url=reference_image_url, photo_attestation=asset_attestation, recomposite=True,
            forced_format_id=vsg01_format_id,
            destination_type=destination_type, destination_cta=destination_cta, brand_id=brand_id,
        )
        if vsg01_result is not None:
            uploaded = await _upload_bytes_to_cloudinary(
                vsg01_result["png_bytes"], f"vsg01-{uuid.uuid4().hex[:12]}",
            )
            if uploaded is None:
                print("[Creative] VSG-01 render succeeded but Cloudinary upload failed, "
                      "using the recomposited photo instead", flush=True)
                vsg01_result = None
            else:
                final_image = uploaded
    if final_image is None:
        # No style used: the recomposited photo (background cleaned/replaced, product preserved) is the ad.
        image_url = await generate_ad_image(
            content_for_image, brand_context, seed=description, reference_image=reference_image_url,
            platform=platform,
        )
        final_image = image_url or reference_image_url

    summary = "" if vsg01_result is not None else await describe_ad_image(final_image)
    if summary:
        copy = await write_ad_copy_for_image(
            summary, business_name, category, goal, description, brand_context, city,
            service_area, audience_segment, who_its_for, geo_pockets=geo_pockets,
            destination_type=destination_type, platform=platform,
        )
    else:
        copy = await write_ad_copy(business_name, category, goal, description, brand_context, city,
                                   audience_segment=audience_segment, who_its_for=who_its_for,
                                   service_area=service_area, geo_pockets=geo_pockets,
                                   destination_type=destination_type, platform=platform)
    ad = assemble_creative(copy, final_image, source=CreativeSource.RECOMPOSITE,
                           service_area=service_area, destination_type=destination_type,
                           destination_cta=destination_cta)
    if vsg01_result is not None:
        ad.vsg01_format_id = vsg01_result["format_id"]
        ad.vsg01_format_attributes = vsg01_result["attributes"]
    return ad


def creative_from_existing_post(platform: str, post_id: str, image_url: str, caption: str = "",
                                is_video: bool = False,
                                destination_type: str = DEFAULT_DESTINATION.value,
                                destination_cta: str = "") -> AdCreative:
    """An ad that runs a post the owner already published. Nothing is written or
    generated: the post's own picture and caption are the ad, so the copy shown here is
    only a preview of what Meta will run."""
    ad = assemble_creative(AdCopy(headline="", primary_text=(caption or "")[:500]), image_url,
                           source=CreativeSource.UPLOAD, is_video=is_video,
                           destination_type=destination_type, destination_cta=destination_cta)
    ad.existing_post = {"platform": platform, "post_id": post_id}
    return ad
