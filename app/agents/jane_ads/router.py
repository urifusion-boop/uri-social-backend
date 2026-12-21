"""
Jane + Ads — demo router.

Two endpoints, no auth (internal evidence UI):
  POST /jane-ads/plan   — run the real decision engine + a mock end-to-end
  GET  /jane-ads/demo   — a self-contained HTML page to click through it

The HTML page is served from the backend so it calls /jane-ads/plan same-origin
(no CORS). It uses the ACTUAL decision engine — nothing is duplicated in JS.
"""
from __future__ import annotations

import html

import json
import re
from typing import Optional

import httpx
from fastapi import (
    APIRouter, Body, Depends, File, HTTPException, Query, Request, UploadFile,
)
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel, Field

from app.core.auth_bearer import JWTBearer
from app.dependencies import get_active_brand_context, get_db_dependency

from . import constants as C
from . import measurability as M
from .adapters.mock import MockAdPlatformAdapter
from .decision_engine import apply_platform_override, keep_only_platform, plan_campaign
from .instrumentation import InstrumentationService, MongoInstrumentationStore
from .models import (
    CampaignPlan,
    CampaignRequest,
    CreativeContext,
    CreativeKind,
    Goal,
    OfferType,
    PlanDecision,
    PlanVariant,
    Platform,
    PurchaseBehaviour,
)
from .payments import JaneAdsPayments
from .store import InMemoryWalletStore, MongoWalletStore
from .vsg01_corpus_seed import PLANNED_FORMAT_RECORDS
from .vsg01_corpus_seed import _RECORDS as VSG01_FORMAT_RECORDS
from .vsg01_orchestrator import _BUILDERS as VSG01_WIRED_FORMAT_IDS
from .wallet import InsufficientFundsError, MinimumTopUpError, WalletService

router = APIRouter(prefix="/jane-ads", tags=["Jane + Ads (demo)"])

# Meta's "Deleted campaigns can't be edited" rejection (code=100). Confirmed live
# against a real stale record — see set_meta_campaign_status, which self-heals on it.
META_DELETED_CAMPAIGN_SUBCODE = 1487566

# Shown (via HTTP 503) whenever the AI backend Jane depends on is unreachable —
# OpenAI over quota, timing out, or down. A plain "try again later", never a
# follow-up question, so the UI can't loop pretending it just needs more info.
_AI_DIFFICULTIES = "We're experiencing some difficulties on our end — please try again in a little while."


def _google_connection_message(state: str) -> str:
    from .google_flow import connection_message
    return connection_message(state)


def _said(e: Exception, status: int = 502) -> str:
    """Any failure from Meta, TikTok or Google in plain words, never codes or raw replies.
    The original is printed for the logs."""
    from app.core.plain_errors import is_technical, plain
    from .adapters.meta import MetaAPIError, plain_message
    from .adapters.tiktok import TikTokAdsAPIError
    print(f"[JaneAds] {type(e).__name__}: {e}", flush=True)
    if isinstance(e, MetaAPIError):
        return plain_message(e)
    if isinstance(e, TikTokAdsAPIError):
        said = (e.user_message or "").strip()
        if said and not is_technical(said):
            return f"TikTok didn't accept this: {said.rstrip('.')}."
        return "TikTok didn't accept this. Please try again; if it keeps happening, contact support."
    from .google_flow import GoogleAdsAPIError, friendly_error
    if isinstance(e, GoogleAdsAPIError):
        return friendly_error(e)
    return plain(str(e), status)


def _raise_http_for_meta_error(e: "MetaAPIError") -> None:
    """Meta's ad-account-level rate limit ("too many calls to this ad-account")
    is shared across every caller of that account — heavy testing/usage can trip
    it — and is temporary, unlike a real failure. Surface it as a distinct 429
    with a plain-language message instead of a generic 502, so the caller knows
    to wait rather than assume something is broken."""
    if e.is_rate_limited:
        raise HTTPException(
            status_code=429,
            detail="Meta is briefly rate-limiting this ad account from heavy usage — please wait a few minutes and try again.",
        )
    from .adapters.meta import WhatsAppNotLinked
    if isinstance(e, WhatsAppNotLinked):
        raise HTTPException(status_code=409, detail=whatsapp_not_linked_message(e.whatsapp_number))
    # Meta's full reply (step, codes) is for the logs; the client gets plain words.
    from .adapters.meta import plain_message
    print(f"[MetaAds] launch refused: {e}", flush=True)
    raise HTTPException(status_code=502, detail=plain_message(e))


def whatsapp_not_linked_message(number: str) -> str:
    """What a client sees when Meta won't run their WhatsApp ad: why, and the steps."""
    shown = f"+{number}" if number and not number.startswith("+") else (number or "your WhatsApp number")
    return (
        f"Your Facebook Page doesn't have WhatsApp linked yet, so Meta won't run an ad that "
        f"opens a WhatsApp chat. To link it:\n"
        f"1. Open your Facebook Page and switch into it.\n"
        f"2. Go to Settings → Linked accounts → WhatsApp → Connect.\n"
        f"3. Enter {shown} and the code WhatsApp sends to that phone.\n"
        f"Then launch again — your plan is saved and you haven't been charged."
    )


def _raise_http_for_tiktok_error(e: "TikTokAdsAPIError") -> None:
    """Mirrors _raise_http_for_meta_error's shape. No live-verified rate-limit
    signal exists yet for TikTok's Marketing API the way Meta's is_rate_limited
    flag does — every failure surfaces as a plain 502 until a real account shows
    which `code` values deserve the same special-cased treatment."""
    raise HTTPException(status_code=502, detail=_said(e))


class PlanRequestBody(BaseModel):
    business_name: str = "My Business"
    category: str = ""
    description: str = ""
    goal: Goal = Goal.MESSAGES
    budget_ngn: float = Field(10_000, gt=0)
    has_video: bool = False
    stated_behaviour: Optional[PurchaseBehaviour] = None
    is_new_thing: bool = False
    has_existing_demand: bool = False
    geo: str = ""
    city: str = ""                    # e.g. "Surulere" — enables pin-and-pocket geo
    conversation_cost_ngn: float = Field(500.0, gt=0)
    override_platforms: Optional[list[Platform]] = None   # reject Jane's pick, choose your own
    override_reason: str = ""


async def _plan_and_simulate(
    req: CampaignRequest,
    city: str,
    conversation_cost_ngn: float,
    db: AsyncIOMotorDatabase,
    override_platforms: Optional[list[Platform]] = None,
    override_reason: str = "",
) -> dict:
    """Run the decision engine → geo refinement → a real-wallet/mock-adapter end-to-end.
    Shared by /plan (form) and /understand (natural language). Every call is logged
    (PRD §1.8); an explicit `override_platforms` also logs and applies an override."""
    instrumentation = InstrumentationService(MongoInstrumentationStore(db))
    result = plan_campaign(req, funded_amount_ngn=req.budget_ngn,
                           total_funded_wallets_ngn=req.budget_ngn)
    if result.decision == PlanDecision.ADVISE:
        await instrumentation.record_decision(req.business_id, result)
        return {"decision": "advise", "advice": result.advice.model_dump(),
                "trace": result.advice.trace}

    plan_obj = result.plan
    jane_platforms = [p.platform for p in plan_obj.platforms]
    if override_platforms:
        plan_obj = apply_platform_override(plan_obj, override_platforms)
        await instrumentation.record_override(
            req.business_id, jane_platforms=jane_platforms,
            user_platforms=override_platforms, reason=override_reason,
        )
    await instrumentation.record_decision(
        req.business_id, result, final_platforms=[p.platform for p in plan_obj.platforms],
    )

    # Geo refinement — pin-and-pocket targeting within the chosen platform.
    geo_dump = None
    if city:
        from .geo import geo_for_request
        geo_plan = await geo_for_request(req.business_name, req.category, city,
                                         req.goal, req.description)
        plan_obj.geo = geo_plan
        geo_dump = geo_plan.model_dump()

    # Real wallet + mock adapter: fund, launch, charge each conversation (prepaid-first).
    wallet = WalletService(InMemoryWalletStore())
    await wallet.top_up(req.business_id, req.budget_ngn, reference="demo-topup")
    adapter = MockAdPlatformAdapter(conversation_cost_ngn=conversation_cost_ngn)
    auth = await wallet.authorization_for(req.business_id, req.budget_ngn)
    launch = await adapter.launch_campaign(plan_obj, auth)
    delivered = await adapter.poll_conversations(launch.campaign_id)

    charged, prices = 0, []
    for conv in delivered:
        try:
            txn = await wallet.charge_conversation(
                req.business_id, campaign_id=launch.campaign_id, ad_id=conv.ad_id,
                actual_platform_cost_ngn=conversation_cost_ngn,
            )
            charged += 1
            prices.append(-txn.amount_ngn)
        except InsufficientFundsError:
            break
    balance_after = await wallet.get_balance(req.business_id)
    spent = round(req.budget_ngn - balance_after, 2)

    return {
        "decision": "plan",
        "goal": plan_obj.goal.value,
        "behaviour": plan_obj.behaviour.value,
        "explanation": plan_obj.explanation,
        "trace": plan_obj.trace,
        "per_business_cap_ngn": plan_obj.per_business_cap_ngn,
        "account_cap_ngn": plan_obj.account_cap_ngn,
        "geo": geo_dump,
        "platforms": [p.model_dump() for p in plan_obj.platforms],
        "overridden": bool(override_platforms),
        "jane_recommended_platforms": [p.value for p in jane_platforms] if override_platforms else None,
        "simulation": {
            "conversations_delivered": len(delivered),
            "conversations_charged": charged,
            "prepaid_stopped": charged < len(delivered),
            "price_min_ngn": min(prices) if prices else 0,
            "price_max_ngn": max(prices) if prices else 0,
            "wallet_before_ngn": req.budget_ngn,
            "wallet_after_ngn": balance_after,
            "spent_ngn": spent,
            "cap_respected": spent <= plan_obj.per_business_cap_ngn,
        },
    }



async def _retrieve_for_plan_generation(
    db, parsed, business_id: Optional[str] = None
) -> Optional["RetrievalResult"]:
    """ASC-SPEC-01 v2 §9.2 — retrieval fires AFTER platform selection, so it is scoped
    to the platforms this build will actually use; retrieving earlier returns records
    for platforms that will never run.

    Best-effort by design: the corpus informs plans, it does not generate them (§9.1),
    so a corpus outage must degrade to today's model-prior behaviour rather than block
    a client mid-conversation. An empty result is NOT swallowed — it is logged as a
    coverage gap, because which stage/tier/platform combinations return nothing is the
    seeding roadmap (§8.4).
    """
    try:
        from .entities import ConsumedBy, StrategyPlatform
        from .retrieval import (
            BudgetContext, BusinessProfile, RetrievalRequest, gap_record, retrieve,
        )
        from .store import MongoCoverageGapStore, MongoStrategyStore

        budget_ngn = float(getattr(parsed, "budget_ngn", 0) or 0)
        if budget_ngn <= 0:
            return None
        duration = int(getattr(parsed, "duration_days", 0) or C.DEFAULT_CAMPAIGN_DAYS)
        daily = budget_ngn / (1 + C.VAT_RATE) / max(duration, 1)

        # Sustained capacity is a SEPARATE question from what this campaign can
        # spend (§5.2). Unknown fails closed: every record needing more than one
        # day of continuous spend is excluded rather than optimistically allowed.
        sustained_ngn, sustained_known = None, False
        if business_id:
            from .store import MongoWalletStore
            from .wallet import WalletService
            sustained_ngn, sustained_known = await WalletService(
                MongoWalletStore(db)
            ).sustained_daily_ngn(business_id)

        req = RetrievalRequest(
            stage=ConsumedBy.PLAN_GENERATION,
            # Jane Ads runs on the pooled Meta account; TikTok/Google adapters exist
            # but no live ads path reaches them yet. Sourced here rather than assumed
            # downstream so the day a second platform ships, this is the one edit.
            platforms=[StrategyPlatform.META],
            budget=BudgetContext(
                daily_spend_ngn=daily,
                budget_tier=_budget_tier(budget_ngn),
                sustained_daily_ngn=sustained_ngn,
                sustained_known=sustained_known,
            ),
            profile=BusinessProfile(
                has_video_asset=bool(getattr(parsed, "has_video", False)),
                # outcome capture is ENG step 9, unbuilt — records requiring it
                # correctly stay excluded until it exists.
                records_outcomes=False,
            ),
        )
        result = retrieve(await MongoStrategyStore(db).fetch_approved(), req)
        if not result.records:
            await MongoCoverageGapStore(db).log_gap(gap_record(req))
        return result
    except Exception as e:                       # noqa: BLE001 — never block a build
        print(f"[oneshot] corpus retrieval skipped: {e}", flush=True)
        return None



async def _structure_notes(db, budget_ngn: float, duration_days: int = 0) -> list[dict]:
    """Corpus findings for campaign structure (spec §12), attached to the stored plan
    as auditable notes — NOT fed into the build.

    §12 is explicit that tier rules take precedence over corpus records: a record
    proposing a structure the tier forbids should never have passed the filter, and
    one reaching this point that violates tier rules is a filter defect. The
    structure decisions themselves (ABO/CBO, ad-set count, pacing) are deterministic
    arithmetic in decision_engine, so the corpus records here are review material for
    the operator, not an input the engine should follow.
    """
    try:
        from .entities import ConsumedBy, StrategyPlatform
        from .retrieval import BudgetContext, BusinessProfile, RetrievalRequest, retrieve
        from .store import MongoStrategyStore
        if not budget_ngn or budget_ngn <= 0:
            return []
        days = duration_days or C.DEFAULT_CAMPAIGN_DAYS
        daily = budget_ngn / (1 + C.VAT_RATE) / max(days, 1)
        req = RetrievalRequest(
            stage=ConsumedBy.CAMPAIGN_STRUCTURE,
            platforms=[StrategyPlatform.META],
            budget=BudgetContext(daily_spend_ngn=daily, budget_tier=_budget_tier(budget_ngn)),
            profile=BusinessProfile(),
        )
        res = retrieve(await MongoStrategyStore(db).fetch_approved(), req)
        return [
            {"record_id": r.strategy_id, "version": r.version,
             "claim": r.claim, "score": res.scores.get(r.strategy_id, 0.0)}
            for r in res.records
        ]
    except Exception as e:                       # noqa: BLE001
        print(f"[oneshot] structure notes skipped: {e}", flush=True)
        return []


def _budget_tier(budget_ngn: float) -> int:
    """Spec §5.4 — tier gates structure, separately from the daily-spend floor."""
    if budget_ngn < 15_000:
        return 1
    if budget_ngn < 50_000:
        return 2
    if budget_ngn < 250_000:
        return 3
    return 4


@router.post("/plan")
async def plan(
    body: PlanRequestBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
) -> dict:
    """Form path: structured inputs → plan + geo + wallet simulation."""
    req = CampaignRequest(
        business_id="demo",
        business_name=body.business_name,
        category=body.category,
        description=body.description,
        goal=body.goal,
        budget_ngn=body.budget_ngn,
        creative=CreativeContext(
            kind=CreativeKind.VIDEO if body.has_video else CreativeKind.IMAGE,
            has_video=body.has_video,
        ),
        stated_behaviour=body.stated_behaviour,
        is_new_thing=body.is_new_thing,
        has_existing_demand=body.has_existing_demand,
        geo=body.geo,
    )
    return await _plan_and_simulate(
        req, body.city, body.conversation_cost_ngn, db,
        override_platforms=body.override_platforms, override_reason=body.override_reason,
    )


class UnderstandBody(BaseModel):
    message: str
    business_name: str = ""
    category: str = ""
    conversation_cost_ngn: float = Field(500.0, gt=0)


@router.post("/understand")
async def understand(
    body: UnderstandBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
) -> dict:
    """Natural-language path: Jane reads a plain-English message, extracts the goal/
    budget/behaviour/city herself, then runs the same plan. Asks a follow-up if the
    budget is missing rather than guessing."""
    from .nl import parse_message, to_campaign_request, NlUnavailableError
    try:
        parsed = await parse_message(body.message, body.business_name, body.category)
    except NlUnavailableError:
        raise HTTPException(status_code=503, detail=_AI_DIFFICULTIES)
    req = to_campaign_request(parsed, business_id="demo")
    if req is None:
        return {
            "decision": "need_more",
            "understood": parsed.model_dump(),
            "question": parsed.clarify or "How much would you like to spend?",
        }
    result = await _plan_and_simulate(req, parsed.city, body.conversation_cost_ngn, db)
    result["understood"] = parsed.model_dump()
    return result


class CreativeBody(BaseModel):
    business_name: str = ""
    category: str = ""
    goal: str = "messages"
    description: str = ""
    city: str = ""     # grounds the image in the real place — else a generic look


@router.post("/creative")
async def creative(body: CreativeBody) -> dict:
    """Anonymous demo path: Jane writes copy + generates a generic (no-brand) image
    and attaches the WhatsApp CTA. Falls back to copy-only if generation fails.
    Real, brand-aware generation is the authenticated /creative/for-brand below."""
    from .creative import generate_ad_creative
    ad = await generate_ad_creative(body.business_name, body.category, body.goal,
                                    body.description, city=body.city)
    return ad.model_dump()


# ── Authenticated ad creative — the brand playbook, uploads, and drafts ───────
# Mirrors how normal content creation already works on the platform (PRD Part D2):
# Jane generates via the SAME brand-aware engine, the user can upload their own
# media, or reuse an existing draft they already liked. Always writes fresh copy
# and always attaches the WhatsApp CTA.

class CreativeForBrandBody(BaseModel):
    business_name: str = ""
    category: str = ""
    goal: str = "messages"
    description: str = ""
    city: str = ""                     # grounds the GENERATE image in the real place
    source: str = "generate"           # generate | upload | draft | recomposite
    reference_image_url: str = ""      # required for source=upload/recomposite
    is_video: bool = False             # is reference_image_url a video? (from /creative/upload)
    draft_id: str = ""                 # required for source=draft
    # VSG-01 v3 (§1.2/§6) — the user's own confirmation of what reference_image_url
    # genuinely shows, collected once at upload time (never inferred): "product_photo" |
    # "real_customer_photo" | None. None means exactly what it always meant — use the
    # photo as-is, no format-selection attempt. See creative_from_upload's docstring.
    asset_attestation: Optional[str] = None
    # The user's own pick from POST /jane-ads/creative/suggest-format's alternatives
    # ("change" on the Style row) — None means "use whatever ranks best" (unchanged
    # default behaviour). See select_and_render_vsg01_creative's forced_format_id.
    vsg01_format_id: Optional[str] = None
    # Day 1 -> Day 30 (SEED-078) only: a second real photo of the SAME thing at
    # a later point in time, uploaded via the same POST /jane-ads/creative/upload
    # the first one used. Omitted (the default) means every other format still
    # works exactly as before; Day 1 -> Day 30 itself simply never has content to
    # build without it (fail-open, same as every other format's missing input).
    reference_image_url_2: str = ""
    # source=existing_post: run a post the owner already published. reference_image_url
    # is the post's picture (preview only) and description its caption.
    post_platform: str = ""            # instagram | facebook
    post_id: str = ""


# ── The wizard's Ads step: the ads before the plan (ad_previews.py) ───────────

class AdPreviewBody(BaseModel):
    count: int = 1
    description: str                 # what is advertised, and to whom (the Audience step)
    city: str = ""
    objective: str = ""              # the Goal step's objective (sales, leads, traffic, …)
    destination_type: str = ""       # whatsapp | website | instagram_dm; blank = the brand's own
    budget_ngn: float = 0
    vsg01_format_id: str = ""        # the Style step's pick, for a single ad
    platform: str = "meta"
    # Several ads: what each says (an angle) and its style ("" = Jane's pick). Sets the count.
    ads: list[dict] = []


class AdPreviewRedoBody(BaseModel):
    vsg01_format_id: str = ""        # make it again in this style; "" keeps the ad's style


class AdPreviewEditBody(BaseModel):
    headline: str = ""
    primary_text: str = ""


def _preview_error(e: Exception) -> HTTPException:
    if isinstance(e, PermissionError):
        return HTTPException(status_code=402, detail=str(e))
    if isinstance(e, LookupError):
        return HTTPException(status_code=404, detail=str(e))
    return HTTPException(status_code=400, detail=str(e))


@router.post("/ad-previews")
async def start_ad_preview(body: AdPreviewBody, brand_ctx: dict = Depends(get_active_brand_context),
                           db: AsyncIOMotorDatabase = Depends(get_db_dependency)) -> dict:
    """Jane starts making the campaign's ads; GET the preview to see each as it arrives."""
    from . import ad_previews
    try:
        inputs = ad_previews.clean_inputs(
            description=body.description, city=body.city, objective=body.objective,
            destination_type=body.destination_type, budget_ngn=body.budget_ngn,
            vsg01_format_id=body.vsg01_format_id, platform=body.platform, ads=body.ads)
        return await ad_previews.start(db, brand_id=brand_ctx.get("brand_id") or "",
                                       user_id=brand_ctx["user_id"], count=body.count, inputs=inputs)
    except (PermissionError, LookupError, ValueError) as e:
        raise _preview_error(e)


@router.get("/ad-previews/{preview_id}")
async def get_ad_preview(preview_id: str, brand_ctx: dict = Depends(get_active_brand_context),
                         db: AsyncIOMotorDatabase = Depends(get_db_dependency)) -> dict:
    from . import ad_previews
    doc = await ad_previews.get(db, brand_ctx.get("brand_id") or "", preview_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Those ads weren't found.")
    return doc


@router.patch("/ad-previews/{preview_id}/ads/{index}")
async def edit_ad_preview(preview_id: str, index: int, body: AdPreviewEditBody,
                          brand_ctx: dict = Depends(get_active_brand_context),
                          db: AsyncIOMotorDatabase = Depends(get_db_dependency)) -> dict:
    from . import ad_previews
    try:
        return await ad_previews.edit(db, brand_id=brand_ctx.get("brand_id") or "", preview_id=preview_id,
                                      index=index, headline=body.headline, primary_text=body.primary_text)
    except (LookupError, ValueError) as e:
        raise _preview_error(e)


@router.delete("/ad-previews/{preview_id}/ads/{index}")
async def remove_ad_preview(preview_id: str, index: int, brand_ctx: dict = Depends(get_active_brand_context),
                            db: AsyncIOMotorDatabase = Depends(get_db_dependency)) -> dict:
    from . import ad_previews
    try:
        return await ad_previews.remove(db, brand_id=brand_ctx.get("brand_id") or "", preview_id=preview_id,
                                        index=index)
    except (LookupError, ValueError) as e:
        raise _preview_error(e)


@router.post("/ad-previews/{preview_id}/ads/{index}/redo")
async def redo_ad_preview(preview_id: str, index: int, body: Optional[AdPreviewRedoBody] = None,
                          brand_ctx: dict = Depends(get_active_brand_context),
                          db: AsyncIOMotorDatabase = Depends(get_db_dependency)) -> dict:
    from . import ad_previews
    try:
        return await ad_previews.redo(db, brand_id=brand_ctx.get("brand_id") or "", user_id=brand_ctx["user_id"],
                                      preview_id=preview_id, index=index,
                                      vsg01_format_id=(body.vsg01_format_id if body else ""))
    except (PermissionError, LookupError, ValueError) as e:
        raise _preview_error(e)


@router.get("/existing-posts")
async def existing_posts(
    platform: str = Query("instagram"),
    brand_ctx: dict = Depends(get_active_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
) -> dict:
    """The owner's own recent posts on the connected account, to run as an ad."""
    from . import existing_posts as posts
    try:
        return {"posts": await posts.list_posts(
            db, brand_ctx["user_id"], brand_ctx.get("brand_id"), platform)}
    except posts.PostsError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)


@router.post("/creative/for-brand")
async def creative_for_brand(
    body: CreativeForBrandBody,
    brand_ctx: dict = Depends(get_active_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
) -> dict:
    """Generate/assemble an ad creative for the caller's real brand — pulls the brand
    playbook (colours, voice, fonts) so ads look like the brand, not a template."""
    from .creative import creative_from_draft, creative_from_recomposite, creative_from_upload, generate_ad_creative
    from .destination import get_brand_destination

    user_id = brand_ctx["user_id"]
    brand_id = brand_ctx.get("brand_id")
    # The preview's button (and, for GENERATE, the CTA baked into the image) has to be
    # the brand's real ad destination — otherwise the preview promises WhatsApp and the
    # launched ad opens their website.
    _destination = await get_brand_destination(db, brand_id)
    destination_type = _destination["destination_type"]
    destination_cta = _destination["destination_cta"]

    if body.source == "existing_post":
        if body.post_platform not in ("instagram", "facebook") or not body.post_id:
            raise HTTPException(status_code=400, detail="post_platform and post_id are required for source=existing_post")
        from .creative import creative_from_existing_post
        ad = creative_from_existing_post(
            body.post_platform, body.post_id, body.reference_image_url, body.description,
            is_video=body.is_video, destination_type=destination_type, destination_cta=destination_cta)
    elif body.source == "upload":
        if not body.reference_image_url:
            raise HTTPException(status_code=400, detail="reference_image_url is required for source=upload")
        ad = await creative_from_upload(
            body.business_name, body.category, body.reference_image_url, body.goal,
            body.description, user_id=user_id, db=db, brand_id=brand_id,
            is_video=body.is_video, city=body.city,
            destination_type=destination_type, destination_cta=destination_cta,
            asset_attestation=body.asset_attestation, vsg01_format_id=body.vsg01_format_id,
            day30_photo_url=body.reference_image_url_2 or None,
        )
    elif body.source == "recomposite":
        if not body.reference_image_url:
            raise HTTPException(status_code=400, detail="reference_image_url is required for source=recomposite")
        ad = await creative_from_recomposite(
            body.business_name, body.category, body.reference_image_url, body.goal,
            body.description, user_id=user_id, db=db, brand_id=brand_id, city=body.city,
            destination_type=destination_type, destination_cta=destination_cta,
            asset_attestation=body.asset_attestation, vsg01_format_id=body.vsg01_format_id,
        )
    elif body.source == "draft":
        if not body.draft_id:
            raise HTTPException(status_code=400, detail="draft_id is required for source=draft")
        ad = await creative_from_draft(
            body.business_name, body.category, body.draft_id, user_id, db,
            goal=body.goal, brand_id=brand_id, city=body.city,
            destination_type=destination_type, destination_cta=destination_cta,
        )
        if ad is None:
            raise HTTPException(status_code=404, detail="Draft not found or has no image")
    else:
        ad = await generate_ad_creative(
            body.business_name, body.category, body.goal, body.description,
            user_id=user_id, db=db, brand_id=brand_id, city=body.city,
            destination_type=destination_type, destination_cta=destination_cta,
            vsg01_format_id=body.vsg01_format_id,
        )
    return ad.model_dump()


def _serialize_vsg01_format(record: dict, *, is_planned: bool) -> dict:
    """Shared by GET /jane-ads/ad-formats and POST /jane-ads/creative/suggest-format
    so the two never drift into two different shapes for the same format."""
    if is_planned:
        return {
            "format_id": record["format_id"],
            "name": record["name"],
            "claim": record["claim"],
            "mechanism": record["mechanism"],
            "business_types": record["business_types"],
            "modification_required": record["modification_required"],
            "brand_mark": record["brand_mark"],
            "asset_source": None,
            "layers_used": None,
            "requires": [],
            "status": "planned",
        }
    format_def = record["format_module"].FORMAT
    return {
        "format_id": format_def.format_id,
        "name": format_def.name,
        "claim": record["claim"],
        "mechanism": record["mechanism"],
        "business_types": record["business_types"],
        "modification_required": record["modification_required"],
        "brand_mark": format_def.brand_mark,
        "asset_source": format_def.asset_source,
        "layers_used": format_def.layers_used,
        "requires": format_def.requires,
        "status": "live" if format_def.format_id in VSG01_WIRED_FORMAT_IDS else "built",
    }


@router.get("/ad-formats")
async def list_ad_formats(_token: dict = Depends(JWTBearer())) -> dict:
    """The Visual Styles — Ads library for the Brand Playbook and the in-flow
    'Style: {name}' chip on a generated ad (VSG-01-PROMPTS v2 §6). Read-only,
    not brand-scoped — every business sees the same format library; which
    format actually renders for a given ad is a per-campaign retrieval
    decision (see AdCreative.vsg01_format_id on the generated result), not a
    standing choice made here.

    status:
      "live"    — wired into vsg01_orchestrator._BUILDERS, can actually be
                  generated today
      "built"   — has a real module + corpus record, but not yet wired into
                  generation (News Headline/Day1->Day30/Censored Item need
                  isolated ad accounts that don't exist yet; Humour/Cartoon
                  needs a human-review workflow that doesn't exist yet)
      "planned" — documented in VSG-01-PROMPTS v2, no module built yet
    """
    formats = [_serialize_vsg01_format(r, is_planned=False) for r in VSG01_FORMAT_RECORDS]
    formats += [_serialize_vsg01_format(r, is_planned=True) for r in PLANNED_FORMAT_RECORDS]
    return {"formats": formats}


class SuggestAdFormatBody(BaseModel):
    asset_attestation: Optional[str] = None  # "product_photo" | "real_customer_photo" | None
    recomposite: bool = False
    is_video: bool = False
    # The user's own ad brief so far — enables Layer 2 content-fit ranking
    # (vsg01_orchestrator._content_fit_boost) on top of plain eligibility.
    # Optional and additive: omitted/empty just means no content signal, same
    # eligibility-only ranking as before.
    description: Optional[str] = None


@router.post("/creative/suggest-format")
async def suggest_ad_format(
    body: SuggestAdFormatBody,
    brand_ctx: dict = Depends(get_active_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
) -> dict:
    """The pre-generation 'Style — {name} · change' moment (mirrors
    JaneVideoChat.tsx's plan.style row): the SAME ranking
    select_and_render_vsg01_creative would use for a real generation call,
    computed BEFORE generation so the frontend can show it and let the user
    override it (vsg01_format_id on the actual generate/plan call).

    Returns {"suggested": <format>|null, "alternatives": [<format>...]} —
    null/empty whenever nothing is eligible (a plain video, no eligible
    format for this business, or the VSG-01 corpus has nothing approved yet)
    — never an error, matching every other fail-open point in this system.
    """
    if body.is_video:
        return {"suggested": None, "alternatives": []}

    from .vsg01_orchestrator import VSG01_ISOLATED_AD_ACCOUNT, _vsg01_candidate_params, select_ranked_ad_formats

    candidate_ids, has_product_photo, has_real_customer_photo, _ = _vsg01_candidate_params(
        photo_url="x" if body.asset_attestation else None,  # only presence matters here
        photo_attestation=body.asset_attestation,
        recomposite=body.recomposite,
    )
    ranked = await select_ranked_ad_formats(
        db, has_product_photo=has_product_photo, has_real_customer_photo=has_real_customer_photo,
        isolated_ad_account=VSG01_ISOLATED_AD_ACCOUNT,
        candidate_ids=candidate_ids, description=body.description or "",
    )
    if not ranked:
        return {"suggested": None, "alternatives": []}

    by_id = {r["format_module"].FORMAT.format_id: r for r in VSG01_FORMAT_RECORDS}
    serialized = [
        _serialize_vsg01_format(by_id[s.strategy_id], is_planned=False)
        for s in ranked if s.strategy_id in by_id
    ]
    if not serialized:
        return {"suggested": None, "alternatives": [], "needs_in_brief": {}}
    # Fact-led styles this brief can't support (no event date, no offer, no price...): still listed so
    # the picker can show them greyed with the reason, never suggested.
    from .creative import get_brand_context
    from .vsg01_orchestrator import brief_unmet_needs
    user_id = brand_ctx.get("user_id") or ""
    try:
        brand_context = await get_brand_context(user_id, db, brand_ctx.get("brand_id")) if user_id else {}
    except Exception:
        brand_context = {}
    needs = await brief_unmet_needs(
        body.description or "", (brand_context or {}).get("brand_name", ""),
        (brand_context or {}).get("industry", ""), brand_context,
        only={f["format_id"] for f in serialized},
    )
    ready = [f for f in serialized if f["format_id"] not in needs]
    suggested = ready[0] if ready else None
    from . import ad_image_billing
    from . import concepts as concepts_mod
    listed_ids = {f["format_id"] for f in serialized}
    return {
        # Several ads: the styles that best carry each angle (what each ad says), best first. Ones this
        # brief can't support yet are included (the picker shows them greyed, with what's missing);
        # Jane's pick takes the first one this brief supports that no other ad is using.
        "for_angles": {a: [f for f in concepts_mod.ANGLE_STYLES.get(a, []) if f in listed_ids]
                       for a in concepts_mod.angle_keys()},
        "suggested": suggested,
        "alternatives": [f for f in serialized if f is not suggested],
        "needs_in_brief": needs,
        # What each style costs, and whether that's what's charged yet ("on"); in "shadow" the flat
        # 1 credit is still charged and the picker shows no price.
        "credits": {f["format_id"]: ad_image_billing.price(f["format_id"]) for f in serialized},
        "billing_mode": ad_image_billing.mode(),
    }


@router.get("/creative/drafts")
async def creative_drafts(
    brand_ctx: dict = Depends(get_active_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    limit: int = 10,
) -> dict:
    """List the caller's recent drafts (with images) to pick from — 'maybe the user
    saw something they liked there' — for the source=draft ad creative path."""
    from .creative import list_recent_drafts
    drafts = await list_recent_drafts(brand_ctx["user_id"], db, brand_ctx.get("brand_id"), limit)
    return {"drafts": drafts}


def _wizard_draft_key(brand_ctx: dict) -> str:
    # Personal accounts (no agency brand) still get a working slot of their own.
    return brand_ctx.get("brand_id") or brand_ctx["user_id"]


class WizardDraftBody(BaseModel):
    # Opaque JSON blob — the Campaign Builder wizard's own in-progress state
    # (objective, platform, audience, budget, creative, the last plan/creative
    # seen for each platform, ...). Never read or interpreted here; stored and
    # returned exactly as sent.
    payload: dict


@router.get("/wizard-drafts")
async def list_wizard_drafts(
    brand_ctx: dict = Depends(get_active_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
) -> dict:
    """Every in-progress Campaign Builder run for this brand, most recent
    first — the backstop behind the frontend's own (faster, free) localStorage
    list (campaign-wizard/wizardDraft.ts). Live-reported: a single slot per
    brand silently discarded an earlier unfinished run the moment a second one
    was started, so each draft now keeps its own slot by draft_id."""
    from .wizard_draft import list_drafts
    docs = await list_drafts(db, _wizard_draft_key(brand_ctx))
    return {
        "drafts": [
            {
                "draft_id": d["draft_id"],
                "payload": d.get("payload"),
                "updated_at": d["updated_at"].isoformat() if d.get("updated_at") else None,
            }
            # A draft saved by the old one-slot-per-brand version has no draft_id; it can't be resumed or
            # deleted by id, and reading it crashed this whole list (500), so drafts from another device
            # never loaded. It's skipped.
            for d in docs if d.get("draft_id")
        ]
    }


@router.post("/wizard-draft/{draft_id}")
async def save_wizard_draft(
    draft_id: str,
    body: WizardDraftBody,
    brand_ctx: dict = Depends(get_active_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
) -> dict:
    """Autosave for one in-progress Campaign Builder run, upserted on every
    save. See wizard_draft.py and the frontend's campaign-wizard/
    wizardDraft.ts, which calls this as a backstop behind its own (faster,
    free) localStorage copy."""
    from .wizard_draft import DraftOwnedElsewhere, save_draft
    try:
        await save_draft(db, _wizard_draft_key(brand_ctx), draft_id, body.payload,
                         user_id=brand_ctx.get("user_id"))
    except DraftOwnedElsewhere:
        # 409, not 403: the frontend signs people out on most 403s.
        raise HTTPException(status_code=409, detail="This unfinished ad belongs to another account.")
    return {"ok": True}


@router.delete("/wizard-draft/{draft_id}")
async def delete_wizard_draft(
    draft_id: str,
    brand_ctx: dict = Depends(get_active_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
) -> dict:
    from .wizard_draft import delete_draft
    await delete_draft(db, _wizard_draft_key(brand_ctx), draft_id)
    return {"ok": True}


_UPLOAD_IMAGE_TYPES = {
    "image/png": "png", "image/jpeg": "jpg", "image/jpg": "jpg", "image/webp": "webp",
}
_UPLOAD_VIDEO_TYPES = {
    "video/mp4": "mp4", "video/quicktime": "mov", "video/webm": "webm", "video/x-m4v": "m4v",
}
# A real phone photo routinely lands well past 8MB (the ad-creative upload's original
# hard cap — live-confirmed blocking a genuine 10.8MB JPEG straight off an iPhone).
# _COMPRESS_ABOVE_BYTES is the real, common-case wall: anything past it gets resized/
# re-encoded rather than rejected, so a real user's photo essentially never fails
# outright. _MAX_UPLOAD_IMAGE_BYTES stays as a generous backstop for something
# genuinely pathological (a corrupt file, a 500MB "image") that compression itself
# can't be trusted to handle cheaply.
_COMPRESS_ABOVE_BYTES = 4 * 1024 * 1024       # 4 MB
_MAX_UPLOAD_IMAGE_BYTES = 20 * 1024 * 1024    # 20 MB
_MAX_UPLOAD_VIDEO_BYTES = 100 * 1024 * 1024   # 100 MB — short vertical ad clips
# Ad placements elsewhere in this codebase render at 1080px-wide canvases (creative.py,
# ad_formats/*) — nothing downstream needs a dimension larger than this, and capping it
# here is most of where the real byte savings come from (re-encoding alone helps far
# less on a photo that's already 4000px+ on its long edge).
_COMPRESS_MAX_DIMENSION = 2048
_COMPRESS_JPEG_QUALITY = 85


def _compress_image_if_needed(contents: bytes, content_type: str) -> bytes:
    """Resize/re-encode an oversized image so a real phone photo (routinely 8-15MB)
    almost never gets rejected outright. Always converts to JPEG when it actually
    compresses — a PNG/WEBP under the threshold is returned untouched, preserving
    format for the (rare) small upload. Returns the original bytes unchanged if PIL
    can't decode it or compression doesn't actually help — the caller's own size
    check is still the real gate, this only ever makes an oversized image smaller."""
    if len(contents) <= _COMPRESS_ABOVE_BYTES:
        return contents
    try:
        from io import BytesIO
        from PIL import Image, ImageOps

        img = Image.open(BytesIO(contents))
        img = ImageOps.exif_transpose(img)  # phone photos carry orientation in EXIF,
                                             # not the pixel data — without this a
                                             # re-encode can silently rotate the image
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        img.thumbnail((_COMPRESS_MAX_DIMENSION, _COMPRESS_MAX_DIMENSION), Image.LANCZOS)
        out = BytesIO()
        img.save(out, format="JPEG", quality=_COMPRESS_JPEG_QUALITY, optimize=True)
        compressed = out.getvalue()
        return compressed if len(compressed) < len(contents) else contents
    except Exception as e:
        print(f"[creative_upload] image compression skipped: {e}", flush=True)
        return contents


@router.post("/creative/upload")
async def creative_upload(
    file: UploadFile = File(...),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Upload the user's own photo OR video for the source=upload ad creative path.
    Returns a hosted URL (+ is_video) to pass to /creative/for-brand."""
    is_video = file.content_type in _UPLOAD_VIDEO_TYPES
    ext = _UPLOAD_VIDEO_TYPES.get(file.content_type) or _UPLOAD_IMAGE_TYPES.get(file.content_type)
    if not ext:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type: {file.content_type}. Use PNG/JPG/WEBP or MP4/MOV/WEBM.",
        )
    contents = await file.read()
    max_bytes = _MAX_UPLOAD_VIDEO_BYTES if is_video else _MAX_UPLOAD_IMAGE_BYTES
    if len(contents) > max_bytes:
        raise HTTPException(status_code=400, detail=f"File must be under {max_bytes // (1024*1024)} MB.")

    if not is_video:
        compressed = _compress_image_if_needed(contents, file.content_type)
        if compressed is not contents:
            contents = compressed
            ext = "jpg"
            file_content_type = "image/jpeg"
        else:
            file_content_type = file.content_type
    else:
        file_content_type = file.content_type

    from .creative import _upload_bytes_to_cloudinary
    import uuid as _uuid
    url = await _upload_bytes_to_cloudinary(
        contents, f"upload-{_uuid.uuid4().hex[:12]}",
        resource_type="video" if is_video else "image",
        ext=ext, content_type=file_content_type,
    )
    if not url:
        raise HTTPException(status_code=502, detail="Upload failed, please try again.")
    return {"url": url, "is_video": is_video}


class VideoCheckBody(BaseModel):
    video_url: str = ""              # a video uploaded through /creative/upload or saved in Uri
    youtube_link: str = ""           # or a video already on YouTube
    placement: str = "demand_gen"    # display | demand_gen | pmax


@router.post("/video/check")
async def check_ad_video(body: VideoCheckBody, brand_ctx: dict = Depends(get_active_brand_context)) -> dict:
    """What Google will make of a video before it's used (google_video.py): its length against this
    placement's rules, its shape, its sound, and stills for placements that also show a picture."""
    from . import google_video
    from .adapters.google_visual import normalize_placement
    placement = normalize_placement(body.placement)
    try:
        if body.youtube_link.strip():
            return await google_video.check_youtube(body.youtube_link, placement)
        if not body.video_url.strip():
            raise ValueError("Add a video first.")
        return await google_video.check_upload(body.video_url.strip(), placement)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


_VIDEO_MIME_EXT = {
    "video/mp4": "mp4", "video/quicktime": "mov", "video/webm": "webm",
    "video/x-matroska": "mkv", "video/x-msvideo": "avi", "video/3gpp": "3gp",
}


@router.post("/creative/upload-signature")
async def creative_upload_signature(
    content_type: str = "video/mp4",
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """A presigned S3 PUT URL so the browser uploads a video straight to S3. A phone
    video relayed through /creative/upload on a slow connection outlasts the request
    timeout — this keeps our own backend out of the transfer path entirely, same as
    the Cloudinary signed-upload flow this replaced."""
    from .creative import s3_upload_signature
    import uuid as _uuid
    ext = _VIDEO_MIME_EXT.get(content_type, "mp4")
    signed = s3_upload_signature(f"upload-{_uuid.uuid4().hex[:12]}", ext=ext)
    if not signed:
        raise HTTPException(status_code=503, detail="Uploads aren't available right now.")
    return signed


# ── Real wallet funding via Squad ─────────────────────────────────────────────

class TopUpBody(BaseModel):
    business_id: str
    amount_ngn: float = Field(..., gt=0)
    email: str


@router.post("/wallet/topup")
async def wallet_topup(
    body: TopUpBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    _token: dict = Depends(JWTBearer()),
) -> dict:
    """Start a real Squad checkout to fund a business's ad wallet. Returns the
    checkout URL the customer opens to pay. Nothing is credited until Squad confirms."""
    try:
        result = await JaneAdsPayments(db).initialize_topup(
            body.business_id, body.amount_ngn, body.email
        )
    except MinimumTopUpError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"We couldn't start the payment. {_said(e)}")
    return {"status": "checkout_created", **result}


@router.get("/wallet/topup/{reference}/verify")
async def wallet_topup_verify(
    reference: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    _token: dict = Depends(JWTBearer()),
) -> dict:
    """Verify a top-up with Squad and credit the wallet if it succeeded (idempotent)."""
    return await JaneAdsPayments(db).confirm_topup(reference)


@router.post("/wallet/webhook")
async def wallet_webhook(
    request: Request,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
) -> dict:
    """Squad → us. Credits the wallet on a successful top-up (idempotent).

    No JWT — Squad calls this directly — so the HMAC-SHA512 signature is what
    authenticates it. Without that check, anyone who guessed a reference could POST a
    fake "success" here and credit a real wallet with money nobody paid; "only
    references we created are acted on" is not authentication, because references are
    predictable in shape and returned to the client.

    Rejecting an unsigned or badly-signed call cannot lose a real payment: the
    top-up's reference is persisted client-side and verified directly against Squad
    on the next page load, which credits idempotently by the same reference.
    """
    raw_body = await request.body()
    signature = request.headers.get("x-squad-encrypted-body", "")
    payments = JaneAdsPayments(db)
    if not await payments.verify_webhook_signature(raw_body, signature):
        print("[JaneAdsWallet] rejected webhook with a missing/invalid signature", flush=True)
        raise HTTPException(status_code=401, detail="invalid signature")
    payload = json.loads(raw_body)
    # Onebox delivery top-ups are paid into this same Squad merchant, so their webhooks arrive here too.
    from app.agents.delivery.payments import DeliveryTopups, is_delivery_payment
    if is_delivery_payment(payload):
        return await DeliveryTopups(db).handle_webhook(payload)
    return await payments.handle_webhook(payload)


@router.get("/wallet/{business_id}/balance")
async def wallet_balance(
    business_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    _token: dict = Depends(JWTBearer()),
) -> dict:
    """Current balance + recent ledger entries for a business's ad wallet."""
    wallet = WalletService(MongoWalletStore(db))
    balance = await wallet.get_balance(business_id)
    txns = await wallet.list_transactions(business_id)
    return {
        "business_id": business_id,
        "balance_ngn": balance,
        "transactions": [t.model_dump(mode="json") for t in txns[-20:]],
    }


# ── Chat history (per brand) ──────────────────────────────────────────────────
# The Campaigns chat is entirely client-orchestrated (the frontend calls plan/launch
# endpoints itself and renders its own message list) — there's no single backend call
# that "is" a chat turn to hook persistence into. So the frontend explicitly saves each
# message as it's added, and loads the transcript back on mount. Keyed by brand, not
# user, so it matches how everything else in Jane Ads is scoped (a shared brand inbox,
# not a personal one) and survives a user switching devices.

CHAT_HISTORY_COLLECTION = "jane_ads_chat_messages"


@router.get("/chat/history")
async def jane_chat_history(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """The active brand's saved Campaigns chat transcript, oldest first."""
    brand_id = brand_ctx.get("brand_id")
    if not brand_id:
        return {"messages": []}
    docs = await (db[CHAT_HISTORY_COLLECTION]
                  .find({"brand_id": brand_id}, {"_id": 0, "brand_id": 0, "user_id": 0})
                  .sort("created_at", 1).to_list(length=500))
    return {"messages": docs}


class ChatMessageBody(BaseModel):
    message_id: str
    role: str            # "user" | "jane"
    kind: str             # "text" | "result"
    text: str = ""
    result: Optional[dict] = None   # the full LaunchFromMessageResult, for kind="result"
    thread_id: str = ""             # which campaign thread this belongs to (Tier E)


@router.put("/chat/history/{message_id}")
async def jane_chat_save_message(
    message_id: str,
    body: ChatMessageBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Save (or update) one chat message. PUT + upsert-by-id so this covers both a
    brand-new message AND the existing message being edited in place — e.g. a plan
    card that flips from 'planned' to 'launched' once the user confirms it reuses the
    SAME message_id, so saving it again here just updates that one saved row instead
    of creating a duplicate. When a thread_id is given (Tier E), the message is tagged
    to that thread and the thread's preview/status/title are kept current."""
    from datetime import datetime, timezone
    from .threads import touch_thread, title_from_message

    brand_id = brand_ctx.get("brand_id")
    if not brand_id:
        raise HTTPException(status_code=400, detail="No active brand to save chat history for.")
    now = datetime.now(timezone.utc)
    await db[CHAT_HISTORY_COLLECTION].update_one(
        {"brand_id": brand_id, "message_id": message_id},
        {"$set": {
            "message_id": message_id, "brand_id": brand_id, "user_id": brand_ctx.get("user_id"),
            "role": body.role, "kind": body.kind, "text": body.text, "result": body.result,
            "thread_id": body.thread_id, "updated_at": now,
        }, "$setOnInsert": {"created_at": now}},
        upsert=True,
    )
    if body.thread_id:
        # Keep the thread record fresh: title from the first user line, status as the
        # campaign progresses, preview from the latest text.
        stage = (body.result or {}).get("stage") if body.kind == "result" else None
        status = "launched" if stage == "launched" else "planned" if stage == "planned" else None
        title = title_from_message(body.text) if body.role == "user" else None
        preview = body.text or (f"Plan: {stage}" if stage else None)
        await touch_thread(db, brand_id, body.thread_id, title=title, status=status, preview_text=preview)
    return {"ok": True}


# ── Campaign threads (Tier E) ─────────────────────────────────────────────────
# Each campaign conversation is its own resumable thread. The rail lists them; opening
# one loads its messages; a launched one can be duplicated into a fresh draft.

class NewThreadBody(BaseModel):
    title: str = "New campaign"


@router.get("/threads")
async def jane_list_threads(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """This brand's campaign threads, most-recently-active first."""
    from .threads import list_threads
    return {"threads": await list_threads(db, brand_ctx.get("brand_id"))}


@router.post("/threads")
async def jane_create_thread(
    body: NewThreadBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Start a fresh campaign thread ('+ New')."""
    from .threads import create_thread
    brand_id = brand_ctx.get("brand_id")
    if not brand_id:
        raise HTTPException(status_code=400, detail="No active brand.")
    return await create_thread(db, brand_id, brand_ctx.get("user_id"), body.title)


@router.get("/threads/{thread_id}/history")
async def jane_thread_history(
    thread_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """The messages in one thread, oldest first."""
    from .threads import thread_history
    return {"messages": await thread_history(db, brand_ctx.get("brand_id"), thread_id)}


@router.post("/threads/{thread_id}/duplicate")
async def jane_duplicate_thread(
    thread_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Clone a thread's launched campaign into a NEW draft thread, pre-filled with a
    plain-English brief the user can tweak and relaunch. Returns the new thread plus the
    seed message the frontend sends to rebuild the plan."""
    from .threads import create_thread, seed_message_from_campaign, title_from_message
    brand_id = brand_ctx.get("brand_id")
    if not brand_id:
        raise HTTPException(status_code=400, detail="No active brand.")
    camp = await db["jane_ads_meta_campaigns"].find_one(
        {"brand_id": brand_id, "thread_id": thread_id}, sort=[("created_at", -1)])
    if not camp:
        # Fall back to the most recent campaign for this brand if the thread isn't tagged
        # (legacy campaigns created before threads existed).
        camp = await db["jane_ads_meta_campaigns"].find_one(
            {"$or": [{"brand_id": brand_id}, {"business_id": brand_id}]}, sort=[("created_at", -1)])
    if not camp:
        raise HTTPException(status_code=404, detail="No launched campaign found to duplicate.")
    seed = seed_message_from_campaign(camp)
    thread = await create_thread(db, brand_id, brand_ctx.get("user_id"), title_from_message(seed))
    return {"thread": thread, "seed_message": seed}


@router.delete("/threads/{thread_id}")
async def jane_delete_thread(
    thread_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Remove a conversation from the thread rail. Never touches the brand's actual
    launched campaigns (jane_ads_meta_campaigns) — those keep running in 'My Campaigns'
    regardless of whether their originating chat is deleted; this only clears clutter."""
    from .threads import delete_thread
    brand_id = brand_ctx.get("brand_id")
    if not brand_id:
        raise HTTPException(status_code=400, detail="No active brand.")
    deleted = await delete_thread(db, brand_id, thread_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Thread not found.")
    return {"deleted": True}


# ── Brand WhatsApp number (where leads route) ─────────────────────────────────
# Ads link to wa.me/<this number>, so chats land in the brand's own WhatsApp, not the
# shared Page's inbox. Stored once per brand and reused on every campaign.

class WhatsAppBody(BaseModel):
    whatsapp_number: str


@router.get("/whatsapp")
async def jane_get_whatsapp(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """The active brand's saved WhatsApp number (leads route here), or '' if unset."""
    from .whatsapp import get_brand_whatsapp
    return {"whatsapp_number": await get_brand_whatsapp(db, brand_ctx.get("brand_id"))}


@router.put("/whatsapp")
async def jane_set_whatsapp(
    body: WhatsAppBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Set the active brand's WhatsApp number. Normalizes to the wa.me digits form and
    rejects anything that can't be a real number."""
    from .whatsapp import normalize_wa_number, set_brand_whatsapp
    brand_id = brand_ctx.get("brand_id")
    if not brand_id:
        raise HTTPException(status_code=400, detail="No active brand to save a WhatsApp number for.")
    number = normalize_wa_number(body.whatsapp_number)
    if not number:
        raise HTTPException(status_code=400, detail="That WhatsApp number doesn't look right — please type it in full, e.g. 0803 123 4567.")
    await set_brand_whatsapp(db, brand_id, number)
    return {"whatsapp_number": number}


# ── Brand ad destination (WhatsApp / website / Instagram DM) ─────────────────
# WhatsApp is the default and what most brands want, but it was the ONLY option:
# a brand that sells on its site, or whose inbox is Instagram, had no way to point
# an ad anywhere else. All three are plain link ads under the hood (destination.py),
# so nothing about the ad mechanism changes — only where the tap lands.

class DestinationBody(BaseModel):
    destination_type: str              # whatsapp | website | instagram_dm | custom
    website_url: str = ""              # required for destination_type=website
    instagram_username: str = ""       # required for destination_type=instagram_dm
    custom_url: str = ""               # required for destination_type=custom — the exact
                                       # link the user wants, pasted as-is (a Paystack
                                       # checkout, a Google Form, a Linktree, anything)
    destination_cta: str = ""          # which button the ad shows, a key from CTA_CHOICES;
                                       # ignored for whatsapp (Meta's native button)


@router.get("/destination")
async def jane_get_destination(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Where the active brand's ads send people, plus the resolved link so the UI can
    show the exact destination rather than re-deriving it."""
    from .destination import CTA_CHOICES, build_link, coerce_type, cta_label, get_brand_destination

    saved = await get_brand_destination(db, brand_ctx.get("brand_id"))
    dest = coerce_type(saved["destination_type"])
    return {
        **saved,
        "link": build_link(
            dest,
            whatsapp_number=saved["whatsapp_number"],
            website_url=saved["website_url"],
            instagram_username=saved["instagram_username"],
            custom_url=saved["custom_url"],
        ),
        "cta": cta_label(dest, saved["destination_cta"]),
        # So the picker can render the real options instead of hard-coding a list that
        # drifts from what Meta actually accepts.
        "cta_choices": [{"value": k, "label": v[0]} for k, v in CTA_CHOICES.items()],
    }


@router.put("/destination")
async def jane_set_destination(
    body: DestinationBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Point the brand's ads wherever they want: their WhatsApp, their website, their
    Instagram DMs, or — with destination_type=custom — the exact link they paste, with
    the button wording of their choice. Switching TO whatsapp just selects the number
    saved via PUT /whatsapp; the number keeps its own endpoint because the ads
    connection gate reads it too."""
    from .destination import (
        CTA_CHOICES, DestinationType, build_link, coerce_type, cta_label,
        get_brand_destination, set_brand_destination,
    )

    brand_id = brand_ctx.get("brand_id")
    if not brand_id:
        raise HTTPException(status_code=400, detail="No active brand to save a destination for.")
    dest = coerce_type(body.destination_type)
    if dest.value != (body.destination_type or "").strip().lower():
        raise HTTPException(
            status_code=400,
            detail="destination_type must be one of: "
                   + ", ".join(d.value for d in DestinationType),
        )
    if dest == DestinationType.WHATSAPP:
        saved = await get_brand_destination(db, brand_id)
        if not saved["whatsapp_number"]:
            raise HTTPException(
                status_code=400,
                detail="Save a WhatsApp number first (PUT /jane-ads/whatsapp) — ads can't route to a number you haven't given.",
            )
    try:
        saved = await set_brand_destination(
            db, brand_id, dest,
            website_url=body.website_url, instagram_username=body.instagram_username,
            custom_url=body.custom_url, destination_cta=body.destination_cta,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {
        **saved,
        "link": build_link(
            dest,
            whatsapp_number=saved["whatsapp_number"],
            website_url=saved["website_url"],
            instagram_username=saved["instagram_username"],
            custom_url=saved["custom_url"],
        ),
        "cta": cta_label(dest, saved["destination_cta"]),
        "cta_choices": [{"value": k, "label": v[0]} for k, v in CTA_CHOICES.items()],
    }


# ── Per-brand Meta ads connection (Per-Brand Page Connection plan) ───────────
# Distinct from the /whatsapp pair above, which is the WhatsApp number Jane's own
# lead-notification copy references — this is the ads-specific connection gating
# campaign launch: which Facebook Page, ads permission health, and whether THAT
# page's WhatsApp is linked (required for a real Click-to-WhatsApp destination).

@router.get("/meta-connection/status")
async def jane_meta_connection_status(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """The active brand's connection state — one of the six explicit states
    (never inferred from a single boolean), so the frontend can render the exact
    matching prompt. `connect_url` is only meaningful for states that need the
    OAuth grant (NONE/CONTENT_ONLY/EXPIRED/NO_PAGE)."""
    from app.core.config import settings
    from .ads_connection import page_has_whatsapp_linked, resolve_connection_state

    state, ads = await resolve_connection_state(db, brand_ctx.get("user_id"), brand_ctx.get("brand_id"))
    # Whether META says the Page has WhatsApp connected — not whether we have a number
    # on file. Saving a number here only records where leads should land; it does not
    # link it to the Page, which is a manual OTP step in Meta's own Page settings. The
    # difference matters enough to surface: a launch is blocked without the real link,
    # and an ad running without it can never report a conversation. None = couldn't
    # tell (API error), which the client is shown as "unknown", never as "missing".
    page_id = (ads or {}).get("page_id", "")
    whatsapp_linked = await page_has_whatsapp_linked(page_id, settings.META_ADS_ACCESS_TOKEN)
    # Same source as GET /jane-ads/whatsapp and the launch path. The
    # social_connections doc has no whatsapp_number on it, so reading it from there
    # reported "" for brands that had one saved.
    from .whatsapp import get_brand_whatsapp

    ads_whatsapp_number = await get_brand_whatsapp(db, brand_ctx.get("brand_id"))
    return {
        "state": state.value,
        "page_name": (ads or {}).get("account_name", ""),
        "whatsapp_number": ads_whatsapp_number,
        # True/False from Meta itself, or None when it couldn't be determined.
        "whatsapp_linked_to_page": whatsapp_linked,
        # Deep link straight to this Page's WhatsApp settings, so "link it" is one
        # click rather than a hunt through Meta's settings tree.
        "whatsapp_link_url": (
            f"https://business.facebook.com/latest/settings/whatsapp_account?asset_id={page_id}"
            if page_id else ""
        ),
        "connect_url": "/social-media/connect/facebook-ads/initiate",
        # Only meaningful when state == "expired" — which specific ads permissions
        # weren't granted, so the client knows exactly what to re-check on Facebook's
        # consent screen instead of just "reconnect and hope" (confirmed live: a token
        # can be valid but still missing ads_management/pages_manage_ads etc.).
        "missing_scopes": (ads or {}).get("_missing_scopes", []),
        # Also only meaningful when state == "expired": set instead of missing_scopes
        # when the OAuth scopes/token are fine but URI's Business Manager never
        # actually got ADVERTISE access to the page (e.g. Meta rejects the share as
        # a "duplicated asset") — a different failure that needs a different fix
        # (resolving the asset conflict in Meta Business Settings), not just
        # re-consenting to the same scopes.
        "business_manager_error": (ads or {}).get("_business_manager_error", ""),
        # page_not_shared only: Uri's partner request to the Page — "PENDING" while it waits
        # for the owner's approval in Meta Business Suite.
        "access_request_status": (ads or {}).get("access_request_status") or "",
    }


class MetaConnectionWhatsAppBody(BaseModel):
    whatsapp_number: str


@router.put("/meta-connection/whatsapp")
async def jane_meta_connection_set_whatsapp(
    body: MetaConnectionWhatsAppBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Link the brand's WhatsApp number to their ads connection — the step that
    moves ADS_NO_WHATSAPP to READY. Does not itself prove the number is linked
    to the Page in Meta (that's a manual OTP step in Meta's own Page Settings);
    the next real ad-set create surfaces Meta's own rejection if it isn't."""
    from .ads_connection import AdsConnectionRequired, set_whatsapp_number

    try:
        number = await set_whatsapp_number(db, brand_ctx.get("user_id"), brand_ctx.get("brand_id"), body.whatsapp_number)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except AdsConnectionRequired as e:
        raise HTTPException(status_code=409, detail=f"meta_connection_{e.state.value}")
    return {"whatsapp_number": number}


# ── Brand-scoped wallet (what the app UI calls) ───────────────────────────────
# The two endpoints above take an explicit business_id (internal/demo use). The UI
# instead uses these, which derive the wallet key from the active brand context —
# the SAME id _build_campaign_plan spends against — so a user can only ever see and
# fund their own brand's wallet (no business_id in the request to tamper with), and
# the balance shown here is guaranteed to be the one a launch will actually check.

@router.get("/wallet")
async def jane_wallet(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """The active brand's ad-wallet balance + recent ledger, for the wallet view."""
    business_id = brand_ctx.get("brand_id")
    if not business_id:
        return {"balance_ngn": 0.0, "currency": "NGN",
                "min_topup_ngn": C.MIN_TOPUP_NGN, "transactions": []}
    wallet = WalletService(MongoWalletStore(db))
    balance = await wallet.get_balance(business_id)
    txns = await wallet.list_transactions(business_id)
    return {
        "balance_ngn": balance,
        "currency": "NGN",
        "min_topup_ngn": C.MIN_TOPUP_NGN,
        # Newest first — the ledger reads top-down like a bank statement.
        "transactions": [t.model_dump(mode="json") for t in reversed(txns[-20:])],
    }


class JaneWalletFundBody(BaseModel):
    amount_ngn: float = Field(..., gt=0)


@router.post("/wallet/fund")
async def jane_wallet_fund(
    body: JaneWalletFundBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
    token: dict = Depends(JWTBearer()),
) -> dict:
    """Start a Squad checkout to fund the active brand's ad wallet. Returns the
    checkout URL for the client to open. Nothing is credited until Squad confirms
    (via the callback's verify call, or the webhook — both idempotent)."""
    business_id = brand_ctx.get("brand_id")
    if not business_id:
        raise HTTPException(status_code=400, detail="No active brand to fund a wallet for.")
    email = (token.get("claims", {}) or {}).get("email", "")
    if not email:
        raise HTTPException(status_code=400, detail="No billing email on your account.")
    try:
        result = await JaneAdsPayments(db).initialize_topup(business_id, body.amount_ngn, email)
    except MinimumTopUpError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"We couldn't start the payment. {_said(e)}")
    return {"status": "checkout_created", **result}


# ── Google Ads connection (additive — does not touch the Meta/force-to-Meta code
# below, or any of the /meta/* endpoints) ──────────────────────────────────────
# Deliberately under /jane-ads/google/*, never generalizing the existing /jane-ads/
# meta/* paths (those assume one platform on purpose — see the naming convention
# note in the Google adapter design doc). Google Ads has two connection paths (link
# an existing account under URI's MCC, or create a fresh one) — see
# google_ads_connection.py for the full state machine.

@router.get("/google/admin/connect/initiate")
async def jane_google_ads_admin_connect_initiate():
    """One-time, ops-only: redirects to Google's OAuth consent page so URI's own
    admin identity (whoever administers GOOGLE_ADS_MCC_CUSTOMER_ID) can grant Ads-API
    access. Not brand-scoped, not linked from the app UI — visit this URL directly,
    logged into the Google account that has admin access on the MCC. Every real
    Google Ads REST call authenticates as whichever identity does this once (see
    google_ads_connection.py's module docstring for why: Google's agency model
    requires the calling identity to already be a user on the manager account, which
    a brand's own personal Google login never is)."""
    import urllib.parse
    from app.core.config import settings

    client_id = settings.GOOGLE_ADS_CLIENT_ID
    if not client_id:
        raise HTTPException(status_code=500, detail="GOOGLE_ADS_CLIENT_ID not configured")

    _base = (settings.PUBLIC_API_URL or settings.URI_GATEWAY_BASE_API_URL).rstrip("/")
    redirect_uri = f"{_base}/jane-ads/google/admin/connect/callback"
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": "https://www.googleapis.com/auth/adwords",
        "response_type": "code",
        "access_type": "offline",
        "prompt": "consent",
    }
    auth_url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params)
    return RedirectResponse(auth_url)


@router.get("/google/admin/connect/callback")
async def jane_google_ads_admin_connect_callback(
    code: Optional[str] = None,
    error: Optional[str] = None,
    state: Optional[str] = None,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """Exchanges the code and stores it as THE single admin connection (upsert on a
    fixed id — there is only ever one). Plain HTML response, not a redirect back into
    the app: this isn't part of any brand-facing flow, there's nowhere in the UI to
    land."""
    from app.core.config import settings
    from .google_ads_connection import (
        exchange_code_for_tokens, save_admin_connection, GoogleAdsConnectionError,
        finish_signin, identity_manages_mcc, safe_return_to, take_signin_state,
    )

    # A brand owner coming back from "Continue with Google" — same registered
    # redirect URI as the admin connect, told apart by the one-time state we issued.
    if state and state.startswith("b_"):
        import urllib.parse as _up
        state_doc = await take_signin_state(db, state)
        if not state_doc:
            return RedirectResponse(f"{safe_return_to('')}/workspace/?tab=connections&google=error"
                                    f"&reason={_up.quote('That sign-in link expired. Please try again.')}")
        back = f"{state_doc.get('return_to') or safe_return_to('')}/workspace/?tab=connections"
        if error or not code:
            reason = "You cancelled the Google sign-in." if error == "access_denied" else "Google sign-in didn't complete."
            return RedirectResponse(f"{back}&google=error&reason={_up.quote(reason)}")
        outcome = await finish_signin(db, state_doc, code)
        url = f"{back}&google={outcome['outcome']}"
        if outcome.get("detail"):
            url += f"&reason={_up.quote(outcome['detail'])}"
        return RedirectResponse(url)

    if error:
        return HTMLResponse(f"<p>Google Ads admin connect failed: {html.escape(str(error))}</p>", status_code=400)
    if not code:
        return HTMLResponse("<p>Google Ads admin connect failed: missing code.</p>", status_code=400)

    _base = (settings.PUBLIC_API_URL or settings.URI_GATEWAY_BASE_API_URL).rstrip("/")
    redirect_uri = f"{_base}/jane-ads/google/admin/connect/callback"

    try:
        tokens = await exchange_code_for_tokens(code, redirect_uri)
    except GoogleAdsConnectionError as e:
        return HTMLResponse(f"<p>Google Ads admin connect failed: {e}</p>", status_code=502)

    if not tokens.get("refresh_token"):
        # Google only returns this on first consent (or with prompt=consent, always
        # set above) — without it every call fails again the moment this access
        # token expires, so this is a hard failure, not a soft warning.
        return HTMLResponse(
            "<p>Google didn't return a refresh_token — this Google account may have "
            "already granted this app access before. Revoke access at "
            "myaccount.google.com/permissions and try again.</p>",
            status_code=502,
        )

    # This link needs no login, so check the identity before trusting it: only
    # someone who really has URI's manager account may become the admin connection.
    try:
        allowed = await identity_manages_mcc(tokens["access_token"])
    except GoogleAdsConnectionError:
        allowed = False
    if not allowed:
        return HTMLResponse(
            "<p>That Google account doesn't have access to URI's Google Ads manager account, "
            "so it can't be used as the admin connection. Nothing was changed.</p>",
            status_code=403,
        )

    await save_admin_connection(db, tokens)
    return HTMLResponse("<p>Google Ads admin account connected. You can close this tab.</p>")


# ── TikTok Ads — one-time admin advertiser authorization ────────────────────
# Same shape as the Google Ads admin-connect pair above: ops-only, not brand-scoped,
# not linked from the app UI. Confirmed (2026-09) TikTok's Sandbox environment is
# being deprecated entirely — this is what replaces it: a REAL TikTok Ads advertiser
# authorizes the app once via TikTok's own portal consent screen, which hands back a
# real, production access_token + advertiser_id pair. Deliberately does NOT persist
# to Mongo or touch any of the 8 existing TikTokAdsAdapter call sites in this file/
# billing.py — those already read settings.TIKTOK_ADS_ADVERTISER_ID/
# TIKTOK_ADS_ACCESS_TOKEN directly (see adapters/tiktok.py's own docstring: "Phase 1
# callers pass settings.* directly, since there is exactly one shared URI identity
# today"), so the callback below just displays the exchanged credentials for a human
# to paste into .env.staging — same manual-config pattern already documented on
# TIKTOK_ADS_API_BASE. Refactoring those call sites to read a live Mongo connection
# instead is a bigger, separate change if/when this needs to stop being static config.

_TIKTOK_ADS_TOKEN_ENDPOINT = "https://business-api.tiktok.com/open_api/v1.3/oauth2/access_token/"


@router.get("/tiktok-ads/admin/connect/initiate")
async def jane_tiktok_ads_admin_connect_initiate():
    """One-time, ops-only: redirects to TikTok's own advertiser-authorization consent
    page so a real TikTok Ads advertiser can grant this app production Marketing API
    access. Visit this URL directly, logged into the TikTok Ads Manager account that
    should authorize the app — not the deprecated Sandbox Ad Account."""
    import urllib.parse
    from app.core.config import settings

    app_id = settings.TIKTOK_ADS_APP_ID
    if not app_id:
        raise HTTPException(status_code=500, detail="TIKTOK_ADS_APP_ID not configured")

    _base = (settings.PUBLIC_API_URL or settings.URI_GATEWAY_BASE_API_URL).rstrip("/")
    redirect_uri = f"{_base}/jane-ads/tiktok-ads/admin/connect/callback"
    params = {"app_id": app_id, "state": "uri_admin_connect", "redirect_uri": redirect_uri}
    auth_url = "https://business-api.tiktok.com/portal/auth?" + urllib.parse.urlencode(params)
    return RedirectResponse(auth_url)


@router.get("/tiktok-ads/admin/connect/callback")
async def jane_tiktok_ads_admin_connect_callback(
    auth_code: Optional[str] = None,
    code: Optional[str] = None,  # some TikTok flows/docs use "code" instead of "auth_code"
    error: Optional[str] = None,
    state: Optional[str] = None,
):
    """Exchanges the auth code for a real access_token + advertiser_id(s). Plain HTML
    response, not a redirect back into the app — there's nowhere in the UI to land,
    same as Google's admin callback above. Does NOT persist anything (see module note
    above) — displays the exchanged credentials for a human to paste into
    .env.staging as TIKTOK_ADS_ACCESS_TOKEN/TIKTOK_ADS_ADVERTISER_ID."""
    from app.core.config import settings

    if error:
        return HTMLResponse(f"<p>TikTok Ads admin connect failed: {html.escape(str(error))}</p>", status_code=400)
    grant_code = auth_code or code
    if not grant_code:
        return HTMLResponse("<p>TikTok Ads admin connect failed: missing auth_code.</p>", status_code=400)
    if not (settings.TIKTOK_ADS_APP_ID and settings.TIKTOK_ADS_APP_SECRET):
        return HTMLResponse(
            "<p>TikTok Ads admin connect failed: TIKTOK_ADS_APP_ID/TIKTOK_ADS_APP_SECRET not configured.</p>",
            status_code=500,
        )

    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(_TIKTOK_ADS_TOKEN_ENDPOINT, json={
            "app_id": settings.TIKTOK_ADS_APP_ID,
            "secret": settings.TIKTOK_ADS_APP_SECRET,
            "auth_code": grant_code,
        })
    try:
        data = resp.json()
    except ValueError:
        return HTMLResponse(
            f"<p>TikTok Ads admin connect failed: non-JSON response (HTTP {resp.status_code}): "
            f"{resp.text[:500]!r}</p>", status_code=502,
        )

    if data.get("code") not in (0, None):
        return HTMLResponse(
            f"<p>TikTok Ads admin connect failed: {data.get('message', 'unknown error')} "
            f"(code {data.get('code')})</p>", status_code=502,
        )

    token_data = data.get("data") or {}
    access_token = token_data.get("access_token", "")
    advertiser_ids = token_data.get("advertiser_ids") or []
    scope = token_data.get("scope") or []

    advertiser_rows = "".join(f"<li><code>{aid}</code></li>" for aid in advertiser_ids) or "<li>(none returned)</li>"
    return HTMLResponse(f"""
        <p><b>TikTok Ads connected.</b> Paste these into .env.staging (replacing the
        old sandbox values), then redeploy:</p>
        <pre>TIKTOK_ADS_ACCESS_TOKEN={access_token}
TIKTOK_ADS_ADVERTISER_ID={advertiser_ids[0] if advertiser_ids else '(pick one below)'}</pre>
        <p>Authorized advertiser_id(s) — pick the one to actually run ads through if more than one:</p>
        <ul>{advertiser_rows}</ul>
        <p>Granted scope: {', '.join(str(s) for s in scope) or '(none returned)'}</p>
        <p>Also unset/remove TIKTOK_ADS_API_BASE's sandbox override so it falls back
        to the production default — sandbox is deprecated.</p>
        <p>You can close this tab.</p>
    """)


@router.post("/google/connect")
async def jane_google_ads_connect(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Marks this brand as wanting Google Ads. No OAuth roundtrip and nothing for the
    brand to personally authorize — Google Ads API calls authenticate as URI's own
    admin identity, never the brand's own Google login (see
    google_ads_connection.py's module docstring). Idempotent: safe to call again if a
    connection already exists for this brand."""
    import uuid
    from datetime import datetime, timezone
    from .google_ads_connection import get_any_google_ads_connection

    if await get_any_google_ads_connection(db, brand_ctx.get("user_id"), brand_ctx.get("brand_id")):
        return {"status": "already_connected"}

    now = datetime.now(timezone.utc)
    await db["social_connections"].insert_one({
        "id": f"gads_{uuid.uuid4().hex[:12]}",
        "user_id": brand_ctx.get("user_id"),
        "brand_id": brand_ctx.get("brand_id"),
        "platform": "google_ads",
        "connected_via": "google_ads_direct",
        "customer_id": "",
        "manager_link_status": "none",
        "account_name": "",
        "created_account_by_uri": False,
        "connection_status": "active",
        "connected_at": now,
        "updated_at": now,
    })
    return {"status": "connected"}


class GoogleAdsLinkExistingBody(BaseModel):
    customer_id: str


@router.post("/google/connect/link-existing-account")
async def jane_google_ads_link_existing(
    body: GoogleAdsLinkExistingBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Path (a): client already has a Google Ads account — send a manager-link
    invitation. On the known 'already linked to another manager' friction, returns
    a specific, actionable message instead of a generic failure."""
    from .google_ads_connection import (
        AccountNotLinkable,
        AdsConnectionRequired,
        GoogleAdsConnectionError,
        InvalidCustomerId,
        request_manager_link,
    )

    try:
        result = await request_manager_link(
            db, brand_ctx.get("user_id"), brand_ctx.get("brand_id"), body.customer_id,
        )
    except AdsConnectionRequired as e:
        raise HTTPException(status_code=409, detail=_google_connection_message(e.state.value))
    except AccountNotLinkable as e:
        # Google refused for a reason the owner can fix (no such account, a
        # manager account, no admin user...) — say which, as a 400.
        print(f"ℹ️  Google Ads account not linkable: {e}")
        raise HTTPException(status_code=400, detail=str(e))
    except InvalidCustomerId as e:
        # Caught before any Google API call was even made — a client input
        # problem, not a rejected REST call, so 400 (not the 502 below).
        print(f"ℹ️  Invalid Google Ads customer ID entered: {e}")
        raise HTTPException(status_code=400, detail=str(e))
    except GoogleAdsConnectionError as e:
        print(f"⚠️  Google Ads REST failure: {e}")
        raise HTTPException(status_code=502, detail=_said(e))

    if result.get("manager_link_status") == "refused":
        return {
            "manager_link_status": "refused",
            # A specific reason from Google when there is one; otherwise the
            # general guidance for an account another manager is holding.
            "detail": result.get("reason") or (
                "This Google Ads account is already linked to another manager. "
                "Ask the client to remove that link in their account "
                "(Admin → Access and security → Managers) before reconnecting."
            ),
        }
    return result


class GoogleSigninStartBody(BaseModel):
    return_to: str = ""     # the app's own origin, so the browser comes back to the same site


@router.post("/google/connect/signin/start")
async def jane_google_ads_signin_start(
    body: GoogleSigninStartBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """ "Continue with Google": returns the Google sign-in URL. After signing in the
    owner lands back on Connected Accounts with their account linked (one usable
    account) or a list to choose from — no Customer ID to find."""
    from .google_ads_connection import GoogleAdsConnectionError, start_signin

    try:
        url = await start_signin(db, brand_ctx.get("user_id"), brand_ctx.get("brand_id"), body.return_to)
    except GoogleAdsConnectionError as e:
        raise HTTPException(status_code=503, detail=_said(e))
    return {"auth_url": url}


@router.get("/google/connect/signin/accounts")
async def jane_google_ads_signin_accounts(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """The Google Ads accounts the owner's sign-in found, by name. Empty once the
    sign-in is used up or older than its short lifetime."""
    from .google_ads_connection import _fresh_signin, get_any_google_ads_connection, usable_accounts

    conn = await get_any_google_ads_connection(db, brand_ctx.get("user_id"), brand_ctx.get("brand_id"))
    signin = _fresh_signin(conn)
    found = (signin or {}).get("accounts") or []
    return {
        "signed_in": bool(signin),
        "accounts": [{k: a.get(k) for k in ("customer_id", "name", "currency_code")} for a in usable_accounts(found)],
        "other_accounts": len(found) - len(usable_accounts(found)),
    }


class GoogleSigninSelectBody(BaseModel):
    customer_id: str


@router.post("/google/connect/signin/select")
async def jane_google_ads_signin_select(
    body: GoogleSigninSelectBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Link the account the owner picked: URI sends the request and accepts it on
    their behalf, so it is usually linked by the time this returns."""
    from .google_ads_connection import AccountNotLinkable, GoogleAdsConnectionError, link_selected_account

    try:
        return await link_selected_account(db, brand_ctx.get("user_id"), brand_ctx.get("brand_id"), body.customer_id)
    except AccountNotLinkable as e:
        raise HTTPException(status_code=400, detail=str(e))
    except GoogleAdsConnectionError as e:
        print(f"⚠️  Google Ads REST failure: {e}")
        raise HTTPException(status_code=502, detail=_said(e))


class GoogleModeBody(BaseModel):
    mode: str            # "uri" | "own"


@router.post("/google/mode")
async def jane_google_ads_mode(
    body: GoogleModeBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Choose how this brand's Google ads run: in URI's account (nothing to
    connect, the wallet pays everything) or in the brand's own Google Ads account
    (Google bills them for the ad spend, the wallet pays URI's fee). Campaigns
    already running stay where they are."""
    from . import google_flow
    brand_id = brand_ctx.get("brand_id")
    if not brand_id:
        raise HTTPException(status_code=400, detail="Pick a brand first.")
    try:
        mode = await google_flow.set_mode(db, brand_id, body.mode)
    except ValueError:
        raise HTTPException(status_code=400, detail="Choose “Run by URI” or “My own Google Ads account”.")
    ready, reason = await google_flow.readiness(db, brand_ctx.get("user_id"), brand_id)
    return {"mode": mode, "ready": ready, "detail": reason}


@router.post("/google/connection/change-account")
async def jane_google_ads_change_account(
    pause_campaigns: bool = False,
    keep_running: bool = False,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Let go of the chosen Google Ads account and go back to "choose your
    account". Withdraws a pending invitation / removes an accepted link on
    Google's side too. If URI campaigns are still in that account, answers 409
    with the list unless pause_campaigns or keep_running says what to do."""
    return await _release_google_ads(db, brand_ctx, remove=False,
                                     pause_campaigns=pause_campaigns, keep_running=keep_running)


@router.delete("/google/connection")
async def jane_google_ads_disconnect(
    pause_campaigns: bool = False,
    keep_running: bool = False,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Disconnect Google Ads for this brand altogether (also ends the link on
    Google's side). Same campaign check as change-account."""
    return await _release_google_ads(db, brand_ctx, remove=True,
                                     pause_campaigns=pause_campaigns, keep_running=keep_running)


def _campaigns_in_account_message(total: int, running: int) -> str:
    many = total != 1
    them = "them" if many else "it"
    return (
        f"{total} URI campaign{'s are' if many else ' is'} still in this Google Ads account"
        f"{f' ({running} running)' if running else ''}. Once URI lets go of the account it can't pause, "
        f"track or bill {them}. Pause {them} first, or keep {them} running and manage {them} in Google Ads yourself."
    )


async def _release_google_ads(db, brand_ctx: dict, remove: bool,
                              pause_campaigns: bool = False, keep_running: bool = False) -> dict:
    from . import google_flow
    from .google_ads_connection import (
        AccountNotLinkable, AdsConnectionRequired, get_any_google_ads_connection, release_account,
    )

    user_id, brand_id = brand_ctx.get("user_id"), brand_ctx.get("brand_id")
    conn = await get_any_google_ads_connection(db, user_id, brand_id)
    customer_id = (conn or {}).get("customer_id") or ""

    # Once URI lets go of the account it can no longer pause, track or bill the
    # campaigns it launched there. So say which are still there and let the
    # owner choose: pause them first, or leave them running under their own control.
    live: list = []
    paused = 0
    if customer_id and not (conn or {}).get("created_account_by_uri"):
        live = await google_flow.campaigns_in_account(db, brand_id, customer_id)
        if live and not (pause_campaigns or keep_running):
            running = sum(1 for c in live if c["delivery"] in ("Active", "Unknown"))
            raise HTTPException(status_code=409, detail={
                "code": "google_campaigns_in_account",
                "campaigns": live,
                "running": running,
                "message": _campaigns_in_account_message(len(live), running),
            })
        if live and pause_campaigns:
            try:
                paused = await google_flow.pause_campaigns(db, live)
            except google_flow.GoogleAdsAPIError as e:
                raise HTTPException(status_code=502, detail=(
                    f"Couldn't pause every campaign, so nothing was changed: {e}"))

    try:
        result = await release_account(db, user_id, brand_id, remove=remove)
    except AdsConnectionRequired as e:
        raise HTTPException(status_code=409, detail=_google_connection_message(e.state.value))
    except AccountNotLinkable as e:
        raise HTTPException(status_code=409, detail=str(e))
    if live:
        await google_flow.detach_campaigns(db, brand_id, customer_id)
    return {**result, "campaigns_paused": paused,
            "campaigns_left_running": 0 if pause_campaigns else
            sum(1 for c in live if c["delivery"] in ("Active", "Unknown"))}


class GoogleAdsCreateAccountBody(BaseModel):
    account_name: str


@router.post("/google/connect/create-account")
async def jane_google_ads_create_account(
    body: GoogleAdsCreateAccountBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Path (b): client has no Google Ads account — create one fresh under URI's
    MCC (auto-linked, no accept step needed)."""
    from .google_ads_connection import (
        AdsConnectionRequired,
        GoogleAdsConnectionError,
        MccNotEligibleToCreateAccounts,
        create_client_account_under_mcc,
    )

    try:
        return await create_client_account_under_mcc(
            db, brand_ctx.get("user_id"), brand_ctx.get("brand_id"), body.account_name,
        )
    except AdsConnectionRequired as e:
        raise HTTPException(status_code=409, detail=_google_connection_message(e.state.value))
    except MccNotEligibleToCreateAccounts as e:
        # Caught BEFORE the broader GoogleAdsConnectionError below — it's a
        # subclass, so ordering matters. A distinct code (not a generic 502)
        # so the frontend can show the actual guided next step (sign up with
        # Google directly, then link) instead of a dead-end "try again" error.
        print(f"ℹ️  Google Ads account-creation not yet eligible: {e}")
        if e.newly_discovered:
            from app.services.NotificationService import notification_service
            try:
                await notification_service.notify_admin_google_ads_mcc_ineligible(str(e))
            except Exception as notify_err:
                print(f"⚠️ Failed to send Google Ads eligibility alert: {notify_err}")
        raise HTTPException(status_code=409, detail="google_ads_mcc_not_eligible_to_create")
    except GoogleAdsConnectionError as e:
        print(f"⚠️  Google Ads REST failure: {e}")
        raise HTTPException(status_code=502, detail=_said(e))


@router.get("/google/connection/status")
async def jane_google_ads_connection_status(
    refresh: bool = False,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """The active brand's Google Ads connection state. Always returns 200 with the
    state in the body — this is a pure status read, not a pre-flight gate inside a
    build flow, so there's never a reason to raise here (unlike
    resolve_customer_id_for_launch, which does)."""
    from .google_ads_connection import get_admin_connection, owner_approval_settling, refresh_connection
    from .whatsapp import get_brand_whatsapp
    from app.core.config import settings as _settings

    # While an invitation is pending (or on "Check again", refresh=true) this
    # asks Google whether it was accepted — the owner accepts it in Google Ads,
    # so our own record can't know. It used to only re-read our record, which
    # left every linked account "waiting" forever.
    state, conn, sync_error = await refresh_connection(
        db, brand_ctx.get("user_id"), brand_ctx.get("brand_id"), force=refresh,
    )
    wa_number = await get_brand_whatsapp(db, brand_ctx.get("brand_id"))
    # URI-wide, not per-brand (URI has exactly one MCC) — a previously
    # CONFIRMED result from set_mcc_creation_eligibility, not a live check on
    # every status poll. None means never tested yet: the frontend still
    # offers "Create one for me" optimistically in that case, same as before
    # this existed, with the real attempt's own failure handling as the
    # fallback if it turns out not to be eligible after all.
    admin_conn = await get_admin_connection(db)
    can_create_account = (admin_conn or {}).get("mcc_can_create_accounts")
    # URI pays Google: ads run in one of URI's own Google Ads accounts, so the
    # brand has nothing to connect. These say whether that's ready for them.
    from .google_uri_accounts import available as uri_available, brand_account as uri_brand_account
    uri_account = await uri_brand_account(db, brand_ctx.get("brand_id"))
    from . import google_flow
    return {
        # How this brand's Google ads run: "uri" (URI's account, nothing to connect,
        # wallet pays all) or "own" (their account, Google bills them, wallet pays the fee).
        "mode": await google_flow.get_mode(db, brand_ctx.get("brand_id")),
        "uri_managed": await uri_available(db, brand_ctx.get("brand_id")),
        "uri_account_assigned": bool(uri_account),
        "state": state.value,
        "account_name": (conn or {}).get("account_name", ""),
        "customer_id": (conn or {}).get("customer_id", ""),
        "whatsapp_number": wa_number,
        "can_create_account": can_create_account,
        "currency_code": (conn or {}).get("currency_code", ""),
        "manager_link_status": (conn or {}).get("manager_link_status", ""),
        "detail": (conn or {}).get("manager_link_error", ""),
        "created_by_uri": bool((conn or {}).get("created_account_by_uri")),
        "manager_customer_id": settings_mcc_display(),
        "sync_error": sync_error,
        "signin_verified": bool(_settings.GOOGLE_ADS_OAUTH_VERIFIED),
        # We approved the link with the owner's sign-in and Google is still catching up.
        "finishing": owner_approval_settling(conn),
    }


def settings_mcc_display() -> str:
    """URI's manager account ID as Google shows it (123-456-7890), so the owner
    can recognise the request waiting in their Google Ads."""
    from app.core.config import settings

    digits = "".join(ch for ch in str(settings.GOOGLE_ADS_MCC_CUSTOMER_ID or "") if ch.isdigit())
    return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}" if len(digits) == 10 else digits


@router.get("/instrumentation/{business_id}")
async def instrumentation_log(
    business_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    _token: dict = Depends(JWTBearer()),
    limit: int = 100,
) -> dict:
    """Decision + override history for a business (PRD §1.8) — to measure and
    improve Jane: how often she's overridden, and on what kind of call."""
    instrumentation = InstrumentationService(MongoInstrumentationStore(db))
    decisions = await instrumentation.decisions_for(business_id, limit)
    overrides = await instrumentation.overrides_for(business_id, limit)
    return {
        "business_id": business_id,
        "decisions": [d.model_dump(mode="json") for d in decisions],
        "overrides": [o.model_dump(mode="json") for o in overrides],
    }


def _is_ads_admin(token: dict) -> bool:
    """True if the caller's email is on the billing-report allowlist
    (config JANE_ADS_ADMIN_EMAILS). Empty allowlist = nobody (report disabled)."""
    from app.core.config import settings

    allowed = {e.strip().lower() for e in (settings.JANE_ADS_ADMIN_EMAILS or "").split(",") if e.strip()}
    if not allowed:
        return False
    email = ((token.get("claims", {}) or {}).get("email") or "").lower()
    return email in allowed


def _require_ads_admin(token: dict) -> None:
    """Gate the all-customers billing report — 503 if unconfigured, 403 if not allowed,
    so it can never leak every customer's financials by default."""
    from app.core.config import settings

    if not (settings.JANE_ADS_ADMIN_EMAILS or "").strip():
        raise HTTPException(status_code=503, detail="Billing report is not configured.")
    if not _is_ads_admin(token):
        raise HTTPException(status_code=403, detail="Not authorized for the billing report.")


@router.get("/admin/access")
async def admin_access(token: dict = Depends(JWTBearer())) -> dict:
    """Whether the logged-in user may see the billing report — so the UI can show or
    hide the admin view without a hardcoded email list of its own."""
    return {"allowed": _is_ads_admin(token)}


class AdminWalletCreditBody(BaseModel):
    brand_id: str                          # whose wallet to credit
    amount_ngn: float = Field(gt=0)        # any amount — refunds are whatever was charged
    note: str = ""                         # why — recorded alongside the credit


@router.post("/admin/wallet/credit")
async def admin_wallet_credit(
    body: AdminWalletCreditBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
) -> dict:
    """Credit a brand's ad wallet without a payment — testing, refunds, comped balance.
    Admin-only (JANE_ADS_ADMIN_EMAILS), the same gate as the billing report.

    Every other credit path goes through Squad and only moves the balance once the
    payment confirms. That is right for customers and leaves no way to fund a wallet
    for QA, so the reflex is to edit the balance directly in Mongo — which sets a
    number with no transaction behind it. The wallet then disagrees with its own
    history, and the billing report (which sums transactions) under-counts silently.

    This goes through WalletService.top_up like any other credit, so balance,
    total_topped_up and a transaction row move together. The reference records WHO
    comped it, so a manual credit is never mistaken for a real payment in the ledger.
    """
    _require_ads_admin(token)

    import uuid as _uuid

    actor = ((token.get("claims", {}) or {}).get("email") or "unknown").lower()
    reference = f"manual:{actor}:{_uuid.uuid4().hex[:12]}"
    wallet = WalletService(MongoWalletStore(db))
    try:
        # Admin-only, so no payment minimum: refunds are whatever was charged.
        await wallet.top_up(body.brand_id, body.amount_ngn, reference=reference, enforce_minimum=False)
    except MinimumTopUpError as e:
        raise HTTPException(status_code=400, detail=str(e))

    print(f"[admin] {actor} credited {body.brand_id} "
          f"NGN{body.amount_ngn:,.0f} — {body.note or 'no note'}", flush=True)
    return {
        "status": "credited",
        "brand_id": body.brand_id,
        "amount_ngn": body.amount_ngn,
        "balance_ngn": await wallet.get_balance(body.brand_id),
        "reference": reference,
        "credited_by": actor,
        "note": body.note,
    }


class AdminGoogleAccountBody(BaseModel):
    customer_id: str                       # 123-456-7890, under URI's manager account


@router.get("/admin/google/uri-accounts")
async def admin_google_uri_accounts(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
) -> dict:
    """URI's own Google Ads accounts and which brand each one serves."""
    _require_ads_admin(token)
    from .google_uri_accounts import list_accounts
    accounts = await list_accounts(db)
    return {"accounts": accounts, "free": sum(1 for a in accounts if not a.get("brand_id") and a.get("billing_ready"))}


@router.get("/admin/google/manager-accounts")
async def admin_google_manager_accounts(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
) -> dict:
    """Every account under URI's manager account, as Google sees it, and which
    of them are already URI's accounts — to spot a new one and add it."""
    _require_ads_admin(token)
    from .google_flow import friendly_error
    from .google_uri_accounts import manager_accounts
    try:
        return {"accounts": await manager_accounts(db)}
    except Exception as e:
        raise HTTPException(status_code=502, detail=_said(e))


@router.post("/admin/google/uri-accounts")
async def admin_add_google_uri_account(
    body: AdminGoogleAccountBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
) -> dict:
    """Add one of URI's own Google Ads accounts (under URI's manager account,
    paid by URI) so brands can run Google ads in it. Checked with Google first."""
    _require_ads_admin(token)
    from .google_uri_accounts import UriAccountError, add_account
    from .google_flow import friendly_error
    actor = ((token.get("claims", {}) or {}).get("email") or "unknown").lower()
    try:
        return {"account": await add_account(db, body.customer_id, actor)}
    except UriAccountError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=friendly_error(e))


class AdminGoogleCreateBody(BaseModel):
    name: str = "URI - Ads"


@router.post("/admin/google/uri-accounts/create")
async def admin_create_google_uri_account(
    body: AdminGoogleCreateBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
) -> dict:
    """Create a blank URI Google Ads account under the manager account (NGN,
    Lagos time) and add it to URI's accounts — paid automatically if Google
    offers monthly invoicing, otherwise waiting for URI's card in Google Ads."""
    _require_ads_admin(token)
    from .google_flow import friendly_error
    from .google_uri_accounts import UriAccountError, create_account
    actor = ((token.get("claims", {}) or {}).get("email") or "unknown").lower()
    try:
        return {"account": await create_account(db, body.name.strip() or "URI - Ads", actor)}
    except UriAccountError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=_said(e))


@router.get("/admin/google/billing-options")
async def admin_google_billing_options(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
) -> dict:
    """Whether software can pay for new URI accounts (monthly invoicing)."""
    _require_ads_admin(token)
    from .google_flow import friendly_error
    from .google_uri_accounts import billing_options
    try:
        options = await billing_options(db)
    except Exception as e:
        # Admin-only: Google's exact words help more than a friendly summary here.
        raise HTTPException(status_code=502, detail=_said(e))
    return {"automatic_billing": bool(options), "payments_accounts": options}


@router.get("/admin/billing-summary")
async def admin_billing_summary(
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    format: str = "json",
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
):
    """Per-customer ad spend vs. what we billed them, plus grand totals — the finance
    view. For each customer: real ad spend (what Meta charged us), billed (what we
    charged their wallet), and margin (our service fee earned). Optional `from_date`/
    `to_date` (YYYY-MM-DD) window; `format=csv` returns a spreadsheet download.
    Admin-only (JANE_ADS_ADMIN_EMAILS)."""
    from datetime import datetime, timezone

    from .reporting import summarize_billing, to_csv

    _require_ads_admin(token)

    query: dict = {"type": "ad_spend"}
    date_range: dict = {}
    for key, raw in (("$gte", from_date), ("$lte", to_date)):
        if raw:
            try:
                dt = datetime.fromisoformat(raw).replace(tzinfo=timezone.utc)
            except ValueError:
                raise HTTPException(status_code=400, detail=f"Bad date '{raw}' — use YYYY-MM-DD.")
            date_range[key] = dt
    if date_range:
        query["created_at"] = date_range

    txns = await db["jane_ads_transactions"].find(query, {"_id": 0}).to_list(length=100000)
    summary = summarize_billing(txns)

    # Best-effort human label per customer (email of the owning personal brand), so
    # the report isn't just opaque ids. Never fails the report if a lookup misses.
    for row in summary["per_user"]:
        bid = row["business_id"]
        label = ""
        try:
            if bid.startswith("brnd_personal_"):
                user = await db["users"].find_one({"userId": bid[len("brnd_personal_"):]}, {"email": 1})
                label = (user or {}).get("email", "")
        except Exception:
            label = ""
        row["label"] = label

    if format == "csv":
        return Response(
            content=to_csv(summary),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=jane-ads-billing.csv"},
        )
    return {"from_date": from_date, "to_date": to_date, **summary}


class MetaTestLaunchBody(BaseModel):
    business_name: str = "Test Business"
    budget_ngn: float = Field(15_000, gt=0)
    days: int = Field(7, gt=0)
    image_url: str
    headline: str = "Chat With Us"
    primary_text: str = "Chat with us on WhatsApp!"
    page_id: str   # no shared-page fallback exists (Per-Brand Page Connection plan §7)
                    # — pass the specific Page id you're testing against explicitly.


@router.post("/meta/test-launch")
async def meta_test_launch(
    body: MetaTestLaunchBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    _token: dict = Depends(JWTBearer()),
) -> dict:
    """Launches a REAL Meta campaign (created PAUSED — zero spend until a human
    activates it in Ads Manager) against the configured ad account. Lets anyone test
    the live Meta adapter directly rather than trusting a one-off script. Requires
    META_AD_ACCOUNT_ID and META_ADS_ACCESS_TOKEN to be configured, plus an explicit
    page_id — there is no shared-page fallback (Per-Brand Page Connection plan §7)."""
    import uuid
    from app.core.config import settings
    from .adapters.meta import MetaAdPlatformAdapter, MetaAPIError
    from .models import (
        ABTestScope, AdCreative, CampaignPlan, CampaignObjective, Goal, PlatformPlan,
        PurchaseBehaviour, SpendAuthorization,
    )

    if not (settings.META_AD_ACCOUNT_ID and settings.META_ADS_ACCESS_TOKEN):
        raise HTTPException(
            status_code=400,
            detail="Meta ads not configured — need META_AD_ACCOUNT_ID and META_ADS_ACCESS_TOKEN",
        )

    business_id = f"demo_meta_test_{uuid.uuid4().hex[:8]}"
    plan = CampaignPlan(
        business_id=business_id,
        goal=Goal.MESSAGES,
        behaviour=PurchaseBehaviour.DISCOVER,
        platforms=[PlatformPlan(
            platform=Platform.META, budget_ngn=body.budget_ngn, days=body.days,
            variants=1, test_scope=ABTestScope.NONE, objective=CampaignObjective.CONVERSATIONS,
        )],
        per_business_cap_ngn=body.budget_ngn,
        account_cap_ngn=body.budget_ngn,
        page_id=body.page_id,
        creative=AdCreative(image_url=body.image_url, headline=body.headline, primary_text=body.primary_text),
        explanation=f"Real Meta ads test launch for {body.business_name}",
    )
    auth = SpendAuthorization(business_id=business_id, funded_amount_ngn=body.budget_ngn, account_cap_ngn=body.budget_ngn)

    adapter = MetaAdPlatformAdapter(db, access_token=settings.META_ADS_ACCESS_TOKEN)
    try:
        result = await adapter.launch_campaign(plan, auth)
    except MetaAPIError as e:
        _raise_http_for_meta_error(e)
    except (ValueError, NotImplementedError) as e:
        raise HTTPException(status_code=400, detail=str(e))

    return {
        "campaign_id": result.campaign_id,
        "ad_ids": result.ad_ids,
        "note": "Created PAUSED — zero spend. Review and activate it yourself in Ads Manager if you want it live.",
        "ads_manager_url": (
            f"https://adsmanager.facebook.com/adsmanager/manage/campaigns"
            f"?act={settings.META_AD_ACCOUNT_ID}&selected_campaign_ids={result.campaign_id}"
        ),
    }


class TikTokTestLaunchBody(BaseModel):
    business_name: str = "Test Business"
    budget_ngn: float = Field(50_000, gt=0)   # PRD: only route ₦50,000+ wallets to TikTok
    days: int = Field(7, gt=0)
    video_url: str    # TikTok is video-only — a hosted .mp4 TikTok can fetch by URL
    headline: str = "Chat With Us"
    primary_text: str = "Chat with us on WhatsApp!"
    whatsapp_number: str   # TikTok routes to wa.me/<this> — no shared-page fallback exists


@router.post("/tiktok/test-launch")
async def tiktok_test_launch(
    body: TikTokTestLaunchBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    _token: dict = Depends(JWTBearer()),
) -> dict:
    """Launches a REAL TikTok campaign (created DISABLE — TikTok's paused
    equivalent, zero spend until a human activates it in TikTok Ads Manager)
    against the configured advertiser account. Mirrors /meta/test-launch's shape —
    lets anyone exercise the live TikTok adapter directly once real
    TIKTOK_ADS_ADVERTISER_ID/TIKTOK_ADS_ACCESS_TOKEN exist, the same way that
    endpoint was used to first prove the Meta adapter against a real account.
    This is the intended next verification step once Ibukun has real TikTok
    Marketing API credentials — the adapter itself is unit-tested but has never
    run against a live account."""
    import uuid
    from app.core.config import settings
    from .adapters.tiktok import TikTokAdsAdapter, TikTokAdsAPIError
    from .models import (
        ABTestScope, AdCreative, CampaignPlan, CampaignObjective, Goal, PlatformPlan,
        PurchaseBehaviour, SpendAuthorization,
    )

    if not (settings.TIKTOK_ADS_ADVERTISER_ID and settings.TIKTOK_ADS_ACCESS_TOKEN):
        raise HTTPException(
            status_code=400,
            detail="TikTok ads not configured — need TIKTOK_ADS_ADVERTISER_ID and TIKTOK_ADS_ACCESS_TOKEN",
        )

    business_id = f"demo_tiktok_test_{uuid.uuid4().hex[:8]}"
    plan = CampaignPlan(
        business_id=business_id,
        goal=Goal.MESSAGES,
        behaviour=PurchaseBehaviour.DISCOVER,
        platforms=[PlatformPlan(
            platform=Platform.TIKTOK, budget_ngn=body.budget_ngn, days=body.days,
            variants=1, test_scope=ABTestScope.NONE, objective=CampaignObjective.CONVERSATIONS,
        )],
        per_business_cap_ngn=body.budget_ngn,
        account_cap_ngn=body.budget_ngn,
        whatsapp_number=body.whatsapp_number,
        creative=AdCreative(image_url=body.video_url, is_video=True, headline=body.headline, primary_text=body.primary_text),
        explanation=f"Real TikTok ads test launch for {body.business_name}",
    )
    auth = SpendAuthorization(business_id=business_id, funded_amount_ngn=body.budget_ngn, account_cap_ngn=body.budget_ngn)

    adapter = TikTokAdsAdapter(db, advertiser_id=settings.TIKTOK_ADS_ADVERTISER_ID, access_token=settings.TIKTOK_ADS_ACCESS_TOKEN)
    try:
        result = await adapter.launch_campaign(plan, auth)
    except TikTokAdsAPIError as e:
        _raise_http_for_tiktok_error(e)
    except (ValueError, NotImplementedError) as e:
        raise HTTPException(status_code=400, detail=str(e))

    return {
        "campaign_id": result.campaign_id,
        "ad_ids": result.ad_ids,
        "note": "Created DISABLE (paused) — zero spend. Review and activate it from Campaign Manager if you want it live.",
        "ads_manager_url": f"https://ads.tiktok.com/i18n/perf/campaign?aadvid={settings.TIKTOK_ADS_ADVERTISER_ID}",
    }


class GoogleTestLaunchBody(BaseModel):
    business_name: str = "Test Business"
    category: str = ""            # what the business is, e.g. "document automation software"
    description: str = ""         # a sentence about what it sells — Jane derives the keywords from this
    geo: str = "Lagos"            # where customers search from
    budget_ngn: float = Field(35_000, gt=0)
    days: int = Field(7, gt=0)
    headline: str = ""            # optional; keywords fill the rest
    primary_text: str = ""
    placement: str = "search"     # search | display | demand_gen | pmax
    image_url: str = ""           # the picture, for the visual placements
    logo_url: str = ""


@router.post("/google/test-launch")
async def google_test_launch(
    body: GoogleTestLaunchBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Creates a REAL Google Search campaign in the active brand's OWN linked
    Google Ads account, entirely PAUSED (campaign, ad group and ad) — zero
    spend until a human enables it in Google Ads. Mirrors /meta/test-launch and
    /tiktok/test-launch: the way to prove the live adapter against a real
    account before the campaign flow relies on it.

    Uses the same pre-flight gate a real launch will (linked account checked
    against Google, WhatsApp number present) and never a shared account."""
    import uuid
    from .adapters.google import GoogleAdsAdapter, GoogleAdsAPIError, LowClicksWarning
    from .google_ads_connection import (
        AdsConnectionRequired, GoogleAdsConnectionError, resolve_customer_id_for_launch,
    )
    from .models import (
        ABTestScope, AdCreative, CampaignPlan, CampaignObjective, Goal, PlatformPlan,
        PurchaseBehaviour, SpendAuthorization,
    )

    try:
        conn = await resolve_customer_id_for_launch(db, brand_ctx.get("user_id"), brand_ctx.get("brand_id"))
    except AdsConnectionRequired as e:
        raise HTTPException(status_code=409, detail=_google_connection_message(e.state.value))
    except GoogleAdsConnectionError as e:
        raise HTTPException(status_code=502, detail=_said(e))

    business_id = f"google_test_{uuid.uuid4().hex[:8]}"
    creative = None
    if body.headline.strip() or body.image_url:
        creative = AdCreative(image_url=body.image_url, headline=body.headline.strip(),
                              primary_text=body.primary_text.strip() or body.headline.strip())
    plan = CampaignPlan(
        business_id=business_id,
        goal=Goal.MESSAGES,
        behaviour=PurchaseBehaviour.SEARCH,
        platforms=[PlatformPlan(
            platform=Platform.GOOGLE, budget_ngn=body.budget_ngn, days=body.days,
            variants=1, test_scope=ABTestScope.NONE, objective=CampaignObjective.CONVERSATIONS,
        )],
        per_business_cap_ngn=body.budget_ngn,
        account_cap_ngn=body.budget_ngn,
        whatsapp_number=conn["whatsapp_number"],
        creative=creative,
        google_keyword_context={"category": body.category or body.business_name,
                                "description": body.description, "geo": body.geo,
                                "placement": body.placement, "business_name": body.business_name,
                                "logo_url": body.logo_url},
        explanation=f"Real Google Ads test launch for {body.business_name}",
    )
    auth = SpendAuthorization(business_id=business_id, funded_amount_ngn=body.budget_ngn,
                              account_cap_ngn=body.budget_ngn)
    adapter = GoogleAdsAdapter(
        db, customer_id=conn["customer_id"], login_customer_id=conn["login_customer_id"],
        access_token=conn["access_token"], currency_code=conn.get("currency_code", ""),
    )
    try:
        result = await adapter.launch_campaign(plan, auth)
    except LowClicksWarning as e:
        raise HTTPException(status_code=400, detail=str(e))
    except GoogleAdsAPIError as e:
        raise HTTPException(status_code=502, detail=_said(e))
    except (ValueError, NotImplementedError) as e:
        raise HTTPException(status_code=400, detail=str(e))

    return {
        "campaign_id": result.campaign_id,
        "ad_ids": result.ad_ids,
        "customer_id": conn["customer_id"],
        "currency_code": conn.get("currency_code", ""),
        "note": "Created PAUSED — zero spend. Review it in Google Ads and enable it yourself if you want it live.",
        "ads_manager_url": f"https://ads.google.com/aw/campaigns?__c={conn['customer_id']}",
    }


async def _google_test_adapter(db, brand_ctx: dict, campaign_id: str):
    """The adapter for a campaign THIS brand's test launch created — never
    anything else in their Google Ads account."""
    from .adapters.google import COLLECTION as GOOGLE_CAMPAIGNS, GoogleAdsAdapter
    from .google_ads_connection import (
        AdsConnectionRequired, GoogleAdsConnectionError, resolve_customer_id_for_launch,
    )

    try:
        conn = await resolve_customer_id_for_launch(db, brand_ctx.get("user_id"), brand_ctx.get("brand_id"))
    except AdsConnectionRequired as e:
        raise HTTPException(status_code=409, detail=_google_connection_message(e.state.value))
    except GoogleAdsConnectionError as e:
        raise HTTPException(status_code=502, detail=_said(e))
    record = await db[GOOGLE_CAMPAIGNS].find_one({"campaign_id": campaign_id, "customer_id": conn["customer_id"]})
    if not record or not str(record.get("business_id", "")).startswith("google_test_"):
        raise HTTPException(status_code=404, detail="That isn't a test campaign created from here.")
    return GoogleAdsAdapter(
        db, customer_id=conn["customer_id"], login_customer_id=conn["login_customer_id"],
        access_token=conn["access_token"], currency_code=conn.get("currency_code", ""),
    ), record


@router.get("/google/test-launch/{campaign_id}")
async def google_test_launch_read(
    campaign_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Reads a test campaign back from Google — status, budget (account
    currency and naira), ad, keywords, locations — and exercises the calls the
    live flow depends on afterwards: spend, new clicks, and pausing the ad."""
    from .adapters.google import GoogleAdsAPIError

    adapter, record = await _google_test_adapter(db, brand_ctx, campaign_id)
    try:
        info = await adapter.describe_campaign(campaign_id)
        spend = await adapter.fetch_per_ad_spend(campaign_id)
        clicks = await adapter.poll_conversations(campaign_id)
        paused = await adapter.pause_ad(campaign_id, str(record.get("ad_id") or ""))
    except GoogleAdsAPIError as e:
        raise HTTPException(status_code=502, detail=_said(e))
    return {
        **info,
        "checks": {
            "spend_read_ngn": [round(x.spend_ngn, 2) for x in spend],
            "new_clicks": len(clicks),
            "pause_ad_call_ok": paused,
        },
    }


@router.delete("/google/test-launch/{campaign_id}")
async def google_test_launch_remove(
    campaign_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Removes a test campaign (and its budget) from the brand's Google Ads account."""
    from .adapters.google import GoogleAdsAPIError

    adapter, _ = await _google_test_adapter(db, brand_ctx, campaign_id)
    try:
        return await adapter.remove_campaign(campaign_id)
    except GoogleAdsAPIError as e:
        raise HTTPException(status_code=502, detail=_said(e))


class MetaLaunchFromMessageBody(BaseModel):
    message: str                          # plain-English ask, e.g. "get me lunch customers in Surulere, ₦15k"
    # The CLIENT's Meta campaign objective, picked at the start of the conversation.
    # Empty means they have not chosen, and Jane falls back to the objective her goal
    # implies — which is what she always used to do, and got wrong often enough that
    # asking became necessary. See objectives.py.
    objective: str = ""
    # What the client wants people to DO — the follow-up the objective makes necessary
    # (objectives.ACTIONS). Empty is normal: most objectives need no second question,
    # and a plan built before this existed carries none.
    desired_action: str = ""
    business_name: str = ""
    category: str = ""
    conversation_cost_ngn: float = Field(500.0, gt=0)
    creative_source: str = "generate"     # generate | upload | draft | recomposite | ask
    reference_image_url: str = ""         # required for creative_source=upload/recomposite (from
                                          # /creative/upload)
    is_video: bool = False                # is reference_image_url a video?
    # Google video ads: a video already on YouTube (reference_image_url is then its thumbnail),
    # and the picture shown beside a video on Display and Everywhere (google_video.py).
    youtube_video_id: str = ""
    video_still_url: str = ""
    # TikTok-only, additive: 2+ extra photos for a TikTok Carousel Ad, alongside (never
    # instead of) reference_image_url/is_video above — a lone static image isn't a valid
    # TikTok ad unit at all (TikTok is video OR carousel, never single-image), so this is
    # how a photo-only business can still reach TikTok without shooting a video. Ignored
    # entirely for a Meta-bound plan; ignored here too unless there are 2+ URLs (see the
    # tiktok_needs_video gate in _build_campaign_plan).
    carousel_image_urls: list[str] = []
    # Meta-only, additive: more of the client's own photos (uploaded with
    # reference_image_url, which stays the first ad). Each becomes another ad in the same
    # campaign — Meta shows people the one that works best, as with "Make several ads".
    # Ignored for every other platform and for a video upload.
    extra_image_urls: list[str] = []
    draft_id: str = ""                    # required for creative_source=draft (from /creative/drafts)
    # creative_source=preview: the ads the owner already saw and approved on the wizard's Ads step
    # (POST /jane-ads/ad-previews). The plan runs exactly those; nothing is made or charged again.
    preview_id: str = ""
    # creative_source=existing_post: a post already published on the brand's account.
    # reference_image_url is its picture (preview only).
    existing_post_platform: str = ""      # instagram | facebook
    existing_post_id: str = ""
    existing_post_caption: str = ""
    reuse_image_url: str = ""             # a refinement — keep the prior plan's image instead of
                                          # regenerating (a targeting/budget tweak shouldn't burn a
                                          # credit or swap the visual). Ignored for upload/draft.
    thread_id: str = ""                   # the campaign thread this plan belongs to (Tier E),
                                          # tagged onto the pending plan + launched campaign
    ignore_creative_fit_pushback: bool = False  # user already saw the creative_fit_pushback
                                          # early-return (upload/draft/recomposite that Jane
                                          # judges would do better as video) and chose to
                                          # proceed anyway — skips the pushback on resubmit
    selected_plan_variant: Optional[dict] = None  # Multi-Plan Audience Variants (spec
                                          # v1.0.0) — the client resends the EXACT
                                          # PlanVariant dict it was shown in the
                                          # choose_plan_variant stage, so this build uses
                                          # that specific audience rather than the one
                                          # Jane would've picked silently. None → present
                                          # the ranked options instead of proceeding.
    # Why the client asked for another creative (§1.3 — too_busy | wrong_feel |
    # product_wrong | wrong_words | wrong_person | other). The highest-value creative
    # field in the spec and the cheapest to collect: it says which formats produce
    # rejected output, on every creative, including ones that never run. Optional, so
    # the backend captures it the moment the UI starts asking.
    regeneration_reason: str = ""
    target_audience: str = ""             # the client's OWN audience, in their words
                                          # ("gym owners in Lekki aged 25-40") — the
                                          # "none of these" answer to the plan picker.
                                          # A business knows its customers better than
                                          # any generated variant does, so this OUTRANKS
                                          # selected_plan_variant and the brand profile,
                                          # counts as having chosen (so the picker isn't
                                          # re-presented), and drives both the Meta
                                          # interest targeting and the creative's copy.
    # Ad destination (the choose_destination stage) — where a tap on this ad lands.
    # "" uses the brand's saved default (a returning brand is never re-asked);
    # "ask" makes Jane present the picker instead of building; a concrete type uses
    # THAT for this campaign and saves it as the brand's new default.
    destination_type: str = ""            # "" | ask | whatsapp | website | instagram_dm | custom
    destination_value: str = ""           # the one answer, read per type: the number, the
                                          # domain, the handle, or the pasted URL. Blank keeps
                                          # whatever the brand already has for that type.
    destination_cta: str = ""             # which button the ad shows (CTA_CHOICES key);
                                          # ignored for whatsapp, which has Meta's native one
    variant_group_id: str = ""           # ties multiple builds together when the client
                                          # picked more than one variant (one call per
                                          # selected variant, spec §7 "one creative per
                                          # plan") — set by the server on the first
                                          # choose_plan_variant response, echoed back on
                                          # each follow-up selection call
    # VSG-01 v3 (§1.2/§6) — see CreativeForBrandBody's identical field. Required for
    # creative_source=upload/recomposite before a photo-based format can even be
    # attempted; None for generate/draft/ask (no real photo exists on those paths).
    asset_attestation: Optional[str] = None
    # See CreativeForBrandBody's identical field — the "change" pick from
    # POST /jane-ads/creative/suggest-format's alternatives.
    vsg01_format_id: Optional[str] = None
    # See CreativeForBrandBody's identical field — Day 1 -> Day 30 (SEED-078)
    # only, a second real photo of the same thing at a later point in time.
    reference_image_url_2: str = ""
    # Explicit user platform choice — additive on top of Jane's own silent
    # pick, never touching the existing Meta routing/gating. "" (default)
    # keeps today's behaviour exactly as-is (Jane picks, TikTok only when
    # she'd have picked it herself). "tiktok" asks for TikTok specifically —
    # honoured only if TIKTOK_ADS_ADVERTISER_ID/ACCESS_TOKEN are configured
    # and the creative is video (TikTok's hard requirement); otherwise an
    # early_return explains why, same shape as every other early_return here.
    preferred_platform: str = ""          # "" | "meta" | "tiktok" | "google"
    # Where on Google: search | display | demand_gen (YouTube & Discover) | pmax (everywhere).
    google_placement: str = ""
    # The production path, when it isn't plain static/upload (creative_paths.py):
    # "ai_video" uses a finished AI studio video (video_job_id); "ugc" marks the
    # uploaded video as a person on camera, of kind ugc_kind, used with their consent.
    # How many different concepts Jane makes to test in one campaign (Meta, generated
    # images only). Each gets its own ad set and an equal share of the budget.
    concepts: int = 1
    creative_path: str = ""               # "" | ai_video | ugc
    video_job_id: str = ""
    ugc_kind: str = ""                    # creative_paths.UGC_KINDS
    ugc_rights_confirmed: bool = False
    # Multi-platform campaigns (one brief, run separately on several platforms at
    # once): the frontend already knows the exact per-platform budget/day split it
    # wants — set here instead of folded into `message` and left for the NL layer
    # to re-parse, which would risk misreading an injected number. Applied
    # deterministically to `parsed.budget_ngn`/`parsed.days` right after the NL
    # parse, before anything downstream (fee markup, wallet gate, PlatformPlan)
    # reads them. "" preferred_platform + these overrides is still a normal,
    # single-platform plan — nothing else about this request changes.
    budget_ngn_override: Optional[float] = None
    days_override: Optional[int] = None
    # Ties this plan to its sibling plans launched for the SAME brief on other
    # platforms, so they can later be queried/reported on together. Purely a
    # passthrough tag — stored on CampaignPlan and each adapter's campaign
    # record, never read by any planning/launch decision.
    campaign_group_id: Optional[str] = None


class _PlanBuildResult(BaseModel):
    """Everything both the one-shot endpoint and the plan-then-launch endpoints need,
    after Jane has understood the message and worked out what to do — but before
    either of them decides whether/when to actually touch Meta. `plan` already has
    `page_id` and `creative` attached, so callers can persist or launch it as-is."""
    business_id: str
    req: CampaignRequest
    plan: CampaignPlan
    jane_platforms: list[str]
    forced_to_meta: bool
    geo_dump: Optional[dict] = None
    understood: dict
    budget_estimate: Optional[dict] = None   # set when budget_ngn was computed from a stated
                                              # customer-count rather than a stated Naira amount
    summary: Optional[dict] = None            # Tier C — the structured "Jane Campaign Summary"
                                              # (each choice + its why, plus reach/click estimates)
    thread_id: str = ""                       # Tier E — the campaign thread this belongs to
    variant_group_id: str = ""                # Multi-Plan Audience Variants — ties this
                                              # build to sibling builds from the same
                                              # variant-choice session, if any (spec §7)
    audience_text: str = ""                   # the words the audience targeting was
                                              # resolved FROM — replayed when a client
                                              # edits the plan, so the rebuilt summary
                                              # describes the same audience Jane did
    selected_plan_variant: Optional[dict] = None  # the PlanVariant this build actually
                                              # used, if any — surfaced back to the
                                              # client so the plan card can show which
                                              # audience it's for
    # TEMP (2026-09-17, per explicit user request — revert when real TikTok testing
    # is done): true when URI's 10% service fee was skipped for this plan. Only ever
    # set when body.preferred_platform == "tiktok", so it can never affect a Meta
    # plan. Threaded through so the wallet gate and the upfront charge at launch
    # agree with what the plan was actually built (and shown to the client) against.
    fee_bypassed: bool = False
    warnings: list[str] = Field(default_factory=list)  # plain-language heads-ups the plan card shows


def _last_known_understood(saved: list[dict]) -> dict:
    """Fold every prior turn's `understood` into one running snapshot, oldest to
    newest — the most recent non-empty value per field wins. See the regression note
    where this is used in _build_campaign_plan: a single re-parse missing a field
    already established earlier in this thread must not silently wipe it."""
    merged: dict = {}
    for m in saved:
        if m.get("kind") == "result" and m.get("role") == "jane":
            for k, v in ((m.get("result") or {}).get("understood") or {}).items():
                if v not in (None, "", [], 0):
                    merged[k] = v
    return merged


_BARE_NUMBER_RE = re.compile(
    r"^[₦naNGN\s]*([\d,]+(?:\.\d+)?)\s*(k)?[₦\s]*$", re.IGNORECASE,
)


def _extract_trailing_bare_budget(message: str, last_assistant_turn: str) -> Optional[float]:
    """Live-confirmed real bug: a client answered a budget question with a bare
    number ("10,000") and the consultant's OWN structured budget_ngn field came
    back None — even though its own next question's prose explicitly said "your
    past spending was ₦10,000", proving it understood the number in context but
    never committed it to the field the rest of the pipeline actually reads. This
    repeated on every later turn (nothing to backfill from — see
    _last_known_understood above), forcing the client to type the same number
    twice before a plan would build.

    Deterministic fallback, independent of the model: `message` is the frontend's
    accumulated brief (each reply appended as its own ". "-separated segment — see
    send() in CampaignsPage.tsx), so the LAST segment is always the client's newest
    raw reply. If that segment is nothing but a bare number (optionally with ₦/
    commas/a "k" thousands suffix) AND the question that prompted it was actually
    about budget/spend (never fires on a bare number answering something else,
    e.g. a phone number or a headcount), treat it as the stated budget."""
    if "budget" not in last_assistant_turn.lower() and "spend" not in last_assistant_turn.lower():
        return None
    segments = [s.strip() for s in message.split(". ") if s.strip()]
    if not segments:
        return None
    m = _BARE_NUMBER_RE.match(segments[-1])
    if not m:
        return None
    value = float(m.group(1).replace(",", ""))
    if m.group(2):  # "10k" -> 10,000
        value *= 1000
    return value if value > 0 else None


async def _resolve_creative_path(body: MetaLaunchFromMessageBody, brand_ctx: dict, db) -> dict:
    """Turn an AI-video or UGC pick into the upload it really is, and return its
    provenance (empty for the plain paths). An AI video is resolved to its single
    merged file here, so every later step treats it exactly like an uploaded video."""
    from . import creative_paths as cp

    if body.creative_path not in ("ai_video", "ugc"):
        return {}
    if body.creative_path == "ai_video":
        try:
            url, job = await cp.resolve_ai_video(db, brand_ctx.get("user_id") or "", body.video_job_id)
        except LookupError as e:
            raise HTTPException(status_code=404, detail=str(e))
        body.creative_source, body.reference_image_url, body.is_video = "upload", url, True
        return cp.provenance("ai_video", video_job_id=body.video_job_id, has_people=cp.video_has_people(job))
    if not body.reference_image_url or not body.is_video:
        raise HTTPException(status_code=400, detail="Upload the creator or customer video first.")
    if body.ugc_kind not in cp.UGC_KINDS:
        raise HTTPException(status_code=400, detail="Say who is in the video.")
    body.creative_source = "upload"
    return cp.provenance("ugc", ugc_kind=body.ugc_kind, rights_confirmed=body.ugc_rights_confirmed)


async def _preview_creative(db, brand_ctx: dict, preview_id: str, plan, creative_platform: str,
                            destination_type, destination_cta: str):
    """The plan's ads, when the owner already saw them on the wizard's Ads step: the first is the
    plan's ad and, on Meta, the rest are the others it tests. Nothing is made or charged here."""
    from . import ad_previews
    from .destination import coerce_type, cta_label
    ready = await ad_previews.ads_for_plan(db, brand_ctx.get("brand_id") or "", preview_id)
    if not ready:
        raise HTTPException(status_code=400, detail="Those ads aren't ready yet. Go back to the Ads step and "
                                                    "wait for Jane to finish them.")
    # Made before the plan settled where the button goes: say what this plan's tap does.
    cta = cta_label(coerce_type(getattr(destination_type, "value", destination_type)), destination_cta)
    for ad in ready:
        ad.cta = cta
    creative = ready[0]
    if creative_platform == Platform.META.value and len(ready) > 1:
        creative.concept = creative.concept or "ad-1"
        plan.concepts = ready[1:]
    return creative


def _listed_areas(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


_PLATFORM_LABELS = {"meta": "Instagram & Facebook", "tiktok": "TikTok", "google": "Google"}


def _objective_label(value: Optional[str]) -> str:
    """The plain label of the objective the client picked, or "" if they haven't."""
    from .objectives import CHOICES
    return next((c["label"] for c in CHOICES if c["value"] == (value or "").strip()), "")


async def _build_campaign_plan(
    body: MetaLaunchFromMessageBody, brand_ctx: dict, db: AsyncIOMotorDatabase,
) -> "_PlanBuildResult | dict":
    """Shared by /meta/launch-from-message (plan + launch in one call) and
    /meta/plan-from-message (plan only, launched later via /meta/plan/{id}/launch) —
    understand the message, decide the platform, refine geo, and produce the ad
    creative, ending with the policy gate (one bad ad risks the whole pooled ad
    account, so it's checked here regardless of which caller is planning).
    Returns a dict with an "early_return" key for the need_more/advise stages —
    the caller should return that dict directly. Raises HTTPException for hard
    failures (bad config, unsupported creative, policy block, generation failure)."""
    import uuid
    from app.core.config import settings
    from .ads_connection import AdsConnectionRequired, resolve_ads_page_for_launch
    from .creative import creative_from_draft, creative_from_recomposite, creative_from_upload, generate_ad_creative, get_brand_context, service_area_from_geo, write_shoot_script
    from .decision_engine import apply_platform_override, as_client_choice, plan_campaign
    from .history import get_campaign_history, remembered_budget_ngn, remembered_business_name, remembered_category
    from .nl import to_campaign_request, NlUnavailableError
    from .jane_consultant import build_history_turns, client_named_areas, consult
    from .threads import thread_history
    from .policy import Severity, review_ad_creative

    from . import google_flow
    from .creative import search_ad_creative

    creative_prov = await _resolve_creative_path(body, brand_ctx, db)

    # Google runs in the brand's OWN linked Google Ads account, so a brand can be
    # ready for Google with no Meta Page at all. Known up front (our own record, no
    # network) because it changes what counts as "not connected" below.
    google_ready, google_not_ready_reason = await google_flow.readiness(
        db, brand_ctx.get("user_id"), brand_ctx.get("brand_id"))
    meta_configured = bool(settings.META_AD_ACCOUNT_ID and settings.META_ADS_ACCESS_TOKEN)
    # TikTok's own ad account is entirely separate from any Meta Page (see
    # adapters/tiktok.py) — a brand explicitly asking for TikTok must never be
    # blocked on Meta config/connection at all. Live-confirmed 2026-10-19: this
    # whole step used to only ever consult google_ready, so a client who picked
    # TikTok but had no Facebook Page connected got "Connect your Facebook Page"
    # before TikTok was ever considered.
    tiktok_ready = bool(settings.TIKTOK_ADS_ADVERTISER_ID and settings.TIKTOK_ADS_ACCESS_TOKEN)
    tiktok_preferred = body.preferred_platform == "tiktok"
    if not meta_configured and not google_ready and not (tiktok_ready and tiktok_preferred):
        raise HTTPException(status_code=400, detail="No ad platform is configured — need Meta, Google, or TikTok credentials")

    # 0. Per-brand Meta ads connection — checked FIRST, before Jane says a word, so a
    # client never designs a whole campaign only to hit a wall at the end (Per-Brand
    # Page Connection plan §3). There is no shared-page fallback: a missing connection
    # fails loudly with the exact state, mapped to its own prompt on the frontend.
    # require_whatsapp=False here: whether WhatsApp is actually needed depends on the
    # campaign's goal, which Jane hasn't determined yet at this point — a followers/
    # engagement campaign never uses it at all. Re-checked strictly once the goal is
    # known, at step 1.6 below. Skipped entirely when TikTok was explicitly asked for
    # and is ready — this check is Meta-only and has nothing to say about TikTok.
    ads_conn = None
    if meta_configured and not (tiktok_preferred and tiktok_ready):
        try:
            ads_conn = await resolve_ads_page_for_launch(
                db, brand_ctx.get("user_id"), brand_ctx.get("brand_id"), require_whatsapp=False,
            )
        except AdsConnectionRequired as e:
            # Live-reported: a client with Instagram & Facebook picked BY NAME
            # (preferred_platform == "meta") but a broken/unapproved Meta
            # connection, and a working Google Ads account, got a silent
            # Google plan instead — "It's picking Google automatically" no
            # matter what they selected. google_ready alone isn't enough to
            # swallow this error: the google_only fallback below is for when
            # Jane is the one choosing between platforms, not for a client
            # who explicitly asked for Meta. Surface the real problem instead
            # of substituting a platform they never asked for.
            if not google_ready or body.preferred_platform == "meta":
                return {"early_return": {
                    "stage": f"meta_connection_{e.state.value}",
                    "understood": {},
                    "page_name": e.page_name,
                }}
    # No Meta Page, but another platform this campaign can actually run on: Google
    # (linked Google Ads account) or TikTok (explicitly asked for, credentials
    # configured). There is no Page, and the WhatsApp number is the brand's own.
    google_only = ads_conn is None and not tiktok_preferred
    tiktok_only = ads_conn is None and tiktok_preferred
    if google_only or tiktok_only:
        from .whatsapp import get_brand_whatsapp
        ads_conn = {"page_id": "",
                    "whatsapp_number": await get_brand_whatsapp(db, brand_ctx.get("brand_id")) or ""}
    page_id = ads_conn["page_id"]

    if body.creative_source in ("upload", "recomposite") and not body.reference_image_url:
        raise HTTPException(status_code=400, detail=f"reference_image_url is required for creative_source={body.creative_source}")
    if body.creative_source == "draft" and not body.draft_id:
        raise HTTPException(status_code=400, detail="draft_id is required for creative_source=draft")
    if body.creative_source == "existing_post" and (
            body.existing_post_platform not in ("instagram", "facebook")
            or not body.existing_post_id or not body.reference_image_url):
        raise HTTPException(status_code=400, detail="existing_post_platform, existing_post_id and "
                                                    "reference_image_url are required for creative_source=existing_post")

    # Tie the campaign to the caller's active brand so it shows up in their
    # campaign list; fall back to a random id only if there's no brand context.
    business_id = brand_ctx.get("brand_id") or f"oneshot_{uuid.uuid4().hex[:8]}"

    # 0.5. Recall — a returning business shouldn't have to re-explain what Jane
    # already learned launching their last campaign here (PRD §6). Only meaningful
    # for a real brand context; a one-shot anonymous business_id has no history.
    history = await get_campaign_history(db, business_id) if brand_ctx.get("brand_id") else []
    # The logged-in brand already has its name + industry on file (the SAME brand
    # playbook normal content generation reads), so Jane must never ask a signed-in
    # brand "what's your business?" — that's the whole point of being logged in.
    # Precedence: what they said in THIS request → what a past campaign remembered →
    # the brand profile on the account.
    brand_profile = (await get_brand_context(brand_ctx.get("user_id", ""), db, brand_ctx.get("brand_id"))
                     if brand_ctx.get("user_id") else {})
    # WHO the business is comes from the brand profile before conversation history.
    # History carried a stale identity from an older thread and outranked the profile,
    # so a Social Media & Marketing Technology brand was planned for as "Living the
    # Truth / Faith-based" — and every downstream plan, audience and ad served that
    # wrong business. History still fills the gap when a profile has no value, and an
    # explicit value on the request still wins over both.
    known_business_name = (body.business_name or brand_profile.get("brand_name", "")
                           or remembered_business_name(history))
    known_category = (body.category or brand_profile.get("industry", "")
                      or remembered_category(history))

    # What the business actually SELLS. The profile holds this and none of it reached
    # the consultant, so Jane reasoned from a name and an industry string alone —
    # which is most of why plans read generic rather than brand-specific.
    # to_brand_context() renames product_description -> business_description, so
    # reading the raw profile key returned nothing and the single most useful
    # sentence the brand has never reached Jane. ideal_customer_profile and tagline
    # are the other two that describe the business rather than style it.
    def _bit(v) -> str:
        if isinstance(v, (list, tuple)):
            return ", ".join(str(x).strip() for x in v if str(x).strip())
        return str(v or "").strip()

    known_offering = " · ".join(
        b for b in (
            _bit(brand_profile.get("business_description")),
            _bit(brand_profile.get("key_products_services")),
            _bit(brand_profile.get("ideal_customer_profile")),
            _bit(brand_profile.get("tagline")),
        ) if b
    )
    known_budget = remembered_budget_ngn(history)

    # 1. Jane (the strategic consultant, jane-strategy-extraction v1.1.0) reads the
    # REAL turn-by-turn conversation — forms a hypothesis, hunts the intermediary/
    # trigger, reasons about geography, and scales question depth to the budget tier
    # — rather than extracting fields off a checklist. The frontend's own flattened
    # "brief so far" string is only the client's fragments with no idea which answer
    # matched which question; feeding ONLY that (no history) made her re-ask the same
    # ground forever. Fetch this thread's saved messages (Jane's own prior questions
    # included) so she can actually track what's already been established.
    saved_messages = (await thread_history(db, brand_ctx.get("brand_id"), body.thread_id)
                      if body.thread_id else [])
    thread_turns = build_history_turns(saved_messages)
    # If the AI is unreachable (quota/outage), surface a clear "try again later"
    # instead of falling through to a follow-up question — otherwise every answer
    # re-triggers the same question (an infinite loop).
    # An audience the client typed themselves ("none of these" on the plan picker) is
    # an ANSWER, so the consultant has to see it BEFORE it parses — it drives the
    # narration and the geography, not just the Meta targeting further down. Read here
    # rather than at step 1.7 for that reason.
    own_audience = (body.target_audience or "").strip()
    try:
        parsed = await consult(body.message, known_business_name, known_category,
                               known_budget, thread_turns, offering=known_offering,
                               stated_audience=own_audience,
                               objective_label=_objective_label(body.objective),
                               budget_override=body.budget_ngn_override,
                               platform_label=_PLATFORM_LABELS.get(body.preferred_platform or "", ""))
    except NlUnavailableError:
        raise HTTPException(status_code=503, detail=_AI_DIFFICULTIES)

    # Live-confirmed regression: budget_ngn (and sometimes city/goal) correctly parsed
    # on one turn came back None/blank on the very next turn — build_history_turns only
    # turns a prior "jane" result into a turn the model can see when it carries a
    # `question` or is stage planned/launched, so a choose_plan_variant turn (no
    # `question` field) is INVISIBLE to the re-parse, and the model re-derives from
    # scratch and drops what it already knew. Backfill from the last turn that actually
    # had each field, so an established fact never silently reverts to "still missing".
    prior_understood = _last_known_understood(saved_messages)
    for field in ("business_name", "category", "goal", "offer_type", "budget_ngn",
                  "desired_conversions", "city", "geo_mode"):
        if not getattr(parsed, field, None) and prior_understood.get(field):
            setattr(parsed, field, prior_understood[field])

    # Multi-platform campaigns: the frontend already knows the exact per-platform
    # budget it wants (it did the split itself, across however many platforms the
    # client picked) and sends it as a real number instead of folding it into
    # `message` for the AI parse to pick back up — safer for a money-critical
    # field than hoping the NL layer reads an injected phrase correctly. Applied
    # before every fallback below so it always wins.
    if body.budget_ngn_override:
        parsed.budget_ngn = body.budget_ngn_override

    # Live-confirmed separate bug: a client answered a budget question with a bare
    # number and the model's own budget_ngn field came back None on that SAME turn
    # (and every turn after — nothing in prior_understood above to backfill from
    # either, since it was never captured even once). Deterministic fallback, only
    # trusted when the question actually being answered was about budget/spend.
    if not parsed.budget_ngn:
        last_assistant = next((t.get("content", "") for t in reversed(thread_turns)
                               if t.get("role") == "assistant"), "")
        bare_budget = _extract_trailing_bare_budget(body.message, last_assistant)
        if bare_budget:
            parsed.budget_ngn = bare_budget

    # 1.5. Backwards budget (PRD §3.1) — the user described an outcome ("20 customers"),
    # not a Naira amount. Convert using this business's own real cost-per-conversation
    # (falls back to the platform floor for a brand-new business with no history yet),
    # so "how much should I spend" is answered from data, not a guess.
    budget_estimate = None
    if (not parsed.budget_ngn or parsed.budget_ngn <= 0) and parsed.desired_conversions:
        from .wallet import WalletService
        from .store import MongoWalletStore

        wallet = WalletService(MongoWalletStore(db))
        trailing_cost = await wallet.trailing_cost_per_conversation(business_id)
        price_per_conversation = WalletService.price_conversation(trailing_cost)
        parsed.budget_ngn = round(parsed.desired_conversions * price_per_conversation, 2)
        budget_estimate = {
            "desired_conversions": parsed.desired_conversions,
            "price_per_conversation_ngn": price_per_conversation,
            "estimated_budget_ngn": parsed.budget_ngn,
        }

    req = to_campaign_request(parsed, business_id=business_id)
    # The consultant settled the budget and dropped its question, but left offer_type
    # empty — and the fallback below asked for the budget again, the answer it had just
    # accepted. Nothing downstream branches on offer_type, so it never blocks a plan.
    if req is None and parsed.budget_ngn and not parsed.offer_type and not parsed.clarify:
        parsed.offer_type = OfferType.OTHER.value
        req = to_campaign_request(parsed, business_id=business_id)
    if req is None:
        clarify = parsed.clarify or ("What are you promoting — a product, a service, an event?"
                                     if parsed.budget_ngn else "How much would you like to spend?")
        if known_budget and not parsed.budget_ngn and "spend" in clarify.lower():
            clarify += f" Last time you spent ₦{known_budget:,.0f} — want to do the same again?"
        return {"early_return": {"stage": "need_more", "understood": parsed.model_dump(), "question": clarify}}

    # ParsedCampaign has no free-text field at all — to_campaign_request maps
    # only its structured fields (business_name/category/goal/budget/city/
    # behaviour flags), so req.description stayed at CampaignRequest's own
    # default ("") for every chat-driven plan, always, regardless of what the
    # business actually wrote. Live-confirmed real-world effect: a business
    # said "We're opening a new branch in Yaba on 1 October, tell people
    # about it" — a genuine, specific, verbatim-checkable fact VSG-01's own
    # content-generation functions exist to read — and every one of them
    # (_content_news_headline, _content_problem_solution, _content_receipt,
    # the new _content_fit_boost classifier, all of them) received "" and had
    # nothing real to work with, so News Headline's own honest
    # "never fabricate an announcement" contract correctly refused to fire,
    # and generation silently fell through to Problem/Solution inventing a
    # generic, business-unrelated situation instead. body.message is the
    # frontend's own accumulated brief for this campaign (CampaignsPage.tsx
    # chains each turn onto the last via briefSoFar specifically so the full
    # context survives across turns, not just the latest reply) — the
    # business's own words, verbatim, exactly what every VSG-01 content
    # function already expects and never invents beyond.
    req.description = body.message

    # URI's fee comes out of the stated budget BEFORE anything is planned, so every
    # decision below — platform split, duration, daily budget, the ad set Meta
    # actually gets — is made against the money that will really be spent on ads.
    # The client's own figure is kept as `stated_budget_ngn` for the wallet gate and
    # the card: it is the whole of what leaves their wallet, and it is the only number
    # they are ever shown. Planning against the stated budget instead would size a
    # campaign the wallet cannot fund, and the old model asked them to fund the fee on
    # top of the number they had just given.
    stated_budget_ngn = req.budget_ngn
    # TEMP (2026-09-17, per explicit user request — revert when real TikTok testing is
    # done): skip URI's fee entirely for a TikTok-requested plan, so funding the wallet
    # to clear TikTok's own real ad-group floor is all that's needed — no markup on
    # top. Gated strictly on the user's own explicit toggle, never on what Jane herself
    # would have picked, so this can never silently apply to a Meta plan.
    fee_bypassed = (body.preferred_platform == "tiktok")
    req.budget_ngn = stated_budget_ngn if fee_bypassed else C.ad_spend_from_budget(stated_budget_ngn)
    from .destination import website_in_text
    _typed_website = website_in_text(body.message)

    # TikTok rejects an ad group under its own daily floor (₦31,000) — at launch, after the
    # wallet check. With no fee taken, the stated budget IS the ad spend, so say so now.
    if fee_bypassed:
        too_low = _tiktok_budget_too_low_message(req.budget_ngn)
        if too_low:
            return {"early_return": {"stage": "need_more", "understood": parsed.model_dump(), "question": too_low}}

    # 1.6. Now that the goal is actually known: a followers/engagement campaign never
    # routes off-platform, so step 0 above deliberately let ADS_NO_WHATSAPP through.
    # Every other goal DOES need a destination — but only a WhatsApp one needs the
    # linked NUMBER; a brand routing to their website or Instagram DMs may legitimately
    # have no number at all. Re-check strictly now, catching it here instead of at launch.
    from .destination import DestinationType, build_link, coerce_type, get_brand_destination
    from .objectives import coerce as objectives_coerce
    brand_destination = await get_brand_destination(db, brand_ctx.get("brand_id"))
    # A destination named on THIS request wins over the brand's saved default;
    # "ask" means the user hasn't chosen yet (the choose_destination stage below),
    # so nothing about the old default should gate them here.
    requested_destination = (body.destination_type or "").strip().lower()
    destination_type = (
        coerce_type(brand_destination["destination_type"])
        if requested_destination in ("", "ask")
        else coerce_type(requested_destination)
    )
    # Only ONCE this campaign's destination has actually been answered — and answered
    # WhatsApp — is a WhatsApp number required. Gating any earlier put the "link your
    # WhatsApp number" wall in front of the question that decides whether a number is
    # wanted at all, so a brand selling on their website was pushed at WhatsApp and
    # never asked for their link.
    needs_whatsapp_number = (
        req.goal != Goal.FOLLOWERS
        and requested_destination not in ("", "ask")
        and destination_type == DestinationType.WHATSAPP
    )
    if needs_whatsapp_number and not ads_conn["whatsapp_number"] and tiktok_only:
        return {"early_return": {
            "stage": "tiktok_connection_no_whatsapp",
            "understood": parsed.model_dump(),
            "question": "Add the WhatsApp number your ads should send people to (Connected Accounts), "
                        "then tell me again and I'll build it.",
        }}
    if needs_whatsapp_number and not ads_conn["whatsapp_number"] and google_only:
        return {"early_return": {
            "stage": "google_connection_no_whatsapp",
            "understood": parsed.model_dump(),
            "question": "Add the WhatsApp number your ads should send people to (Connected Accounts → "
                        "Google Ads), then tell me again and I'll build it.",
        }}
    if needs_whatsapp_number and not ads_conn["whatsapp_number"] and not tiktok_only:
        try:
            ads_conn = await resolve_ads_page_for_launch(db, brand_ctx.get("user_id"), brand_ctx.get("brand_id"))
        except AdsConnectionRequired as e:
            return {"early_return": {
                "stage": f"meta_connection_{e.state.value}",
                "understood": parsed.model_dump(),
                "page_name": e.page_name,
            }}

    # 1.65. Save a destination answer THE MOMENT it arrives on the request — before
    # anything else in this call (the variant picker just below is a live model call
    # that may return a fresh early-return of its own) gets a chance to return first
    # and throw it away. It used to be saved only once we reached the choose_destination
    # gate near the end of this function, which is AFTER the variant picker: a call
    # that both answered the destination AND happened to trip the variant picker (no
    # selected_plan_variant yet) returned choose_plan_variant without ever saving the
    # answer. The next call reopened choose_destination, pre-filled from whatever the
    # brand had on file before — the just-typed answer was gone. Live-reported: an
    # answer of "uricreative.com" vanished and the next turn re-asked with a stale,
    # unrelated "sporteinstein.com" left over from an earlier campaign.
    if req.goal != Goal.FOLLOWERS and requested_destination not in ("", "ask"):
        from .destination import (
            VALUE_FIELD_FOR_TYPE, cta_choice_list, get_brand_destination, options_for_platform,
            selected_for_objective, set_brand_destination,
        )
        # The goal the client has picked so far (None until they have): a destination
        # their goal cannot use is never offered, so a Traffic campaign has no WhatsApp.
        _goal_objective = objectives_coerce(body.objective) or objectives_coerce(body.message)

        def _early_destination_error(error: str) -> dict:
            # No `plan` yet at this point in the build — this only ever fires on a
            # malformed answer (a link that isn't one, a handle that isn't one), so
            # there is no targeting explanation to echo back yet either.
            return {"early_return": {
                "stage": "choose_destination",
                "understood": parsed.model_dump(),
                "question": "Where should people who tap your ad end up?",
                "destination_options": [
                    {**opt, "current": (_typed_website if opt["field"] == "website_url" and _typed_website
                                         else brand_destination.get(opt["field"], ""))}
                    for opt in options_for_platform(tiktok_preferred, _goal_objective)
                ],
                "cta_choices": cta_choice_list(),
                "selected": {
                    "destination_type": selected_for_objective(
                        destination_type, _goal_objective, tiktok_preferred).value,
                    "destination_cta": brand_destination["destination_cta"],
                },
                "error": error,
                "explanation": "",
            }}

        value = (body.destination_value or "").strip()
        field = VALUE_FIELD_FOR_TYPE[destination_type.value]
        if not value and destination_type == DestinationType.WEBSITE and _typed_website:
            # Website chosen with the box left blank: the address already saved wins (it may be the one
            # just typed into the picker); the address written in the brief only when none is saved.
            _saved = await get_brand_destination(db, brand_ctx.get("brand_id"))
            if not (_saved.get("website_url") or "").strip():
                value = _typed_website
        if destination_type == DestinationType.WHATSAPP and value:
            # The number lives in TWO places by existing design: the ads connection
            # (which the launch gate reads) and the brand settings (which the
            # destination reads). Both setters already exist as their own endpoints.
            from .ads_connection import set_whatsapp_number
            from .whatsapp import set_brand_whatsapp
            try:
                number = await set_whatsapp_number(db, brand_ctx.get("user_id", ""), brand_ctx.get("brand_id"), value)
                await set_brand_whatsapp(db, brand_ctx.get("brand_id"), number)
            except ValueError as e:
                return _early_destination_error(str(e))
            except AdsConnectionRequired as e:
                return {"early_return": {
                    "stage": f"meta_connection_{e.state.value}",
                    "understood": parsed.model_dump(), "page_name": e.page_name,
                }}
        try:
            brand_destination = await set_brand_destination(
                db, brand_ctx.get("brand_id"), destination_type,
                destination_cta=body.destination_cta,
                **({field: value} if value and field != "whatsapp_number" else {}),
            )
        except ValueError as e:
            if value:
                return _early_destination_error(str(e))
            # Nothing typed and nothing saved yet: not an error the client made. Leave it unsaved and
            # unanswered; the destination question below asks for the address, pre-filled where we can.
            brand_destination = await get_brand_destination(db, brand_ctx.get("brand_id"))
        else:
            from .threads import mark_destination_answered
            await mark_destination_answered(db, brand_ctx.get("brand_id"), body.thread_id)

    # A budget that can't run is said before the client picks an audience, not after.
    budget_check = plan_campaign(req, funded_amount_ngn=req.budget_ngn, total_funded_wallets_ngn=req.budget_ngn)
    if budget_check.decision == PlanDecision.ADVISE:
        return _budget_advice(parsed, budget_check.advice, stated_budget_ngn, fee_bypassed)

    # 1.7. Multi-Plan Audience Variants (spec v1.0.0) — most businesses have more than
    # one viable audience, and the client knows their customers better than Jane's
    # reasoning does. Present up to five ranked, genuinely-distinct strategies with an
    # argued recommendation, rather than silently picking one — the client picks one
    # (or, budget permitting, more), and THAT audience's own segment/geo/trigger drive
    # the rest of this build. Best-effort: an outage here never blocks planning, it
    # just falls back to today's silent-pick behaviour.
    #
    # A client who typed their OWN audience ("none of these") has chosen just as
    # deliberately as one who tapped a card — so that answer skips the picker too.
    # Without this it regenerated a fresh set of variants and asked again, which reads
    # as the app ignoring what they just told it.
    from .threads import chosen_audience, remember_audience
    selected_variant: Optional[PlanVariant] = None
    variant_dump = body.selected_plan_variant
    remembered: dict = {}
    if variant_dump is None and not own_audience:
        # Answered earlier in this campaign: a later step, or a reload, doesn't resend it.
        remembered = await chosen_audience(db, brand_ctx.get("brand_id"), body.thread_id)
        variant_dump = remembered.get("variant")
        own_audience = (remembered.get("own_audience") or "").strip()
    if variant_dump is not None:
        try:
            selected_variant = PlanVariant.model_validate(variant_dump)
        except Exception as e:
            print(f"[oneshot] selected_plan_variant malformed, ignoring: {e}", flush=True)
    if selected_variant is not None or own_audience:
        await remember_audience(db, brand_ctx.get("brand_id"), body.thread_id,
                                variant=selected_variant.model_dump() if selected_variant else None,
                                own_audience=own_audience if not selected_variant else "")
    # Past this step once with no picker: asking again later would put it up after the
    # client has already answered what comes next, because generation can differ per call.
    if selected_variant is None and not own_audience and not remembered.get("passed"):
        try:
            from .plan_variants import generate_plan_variants, PlanVariantsUnavailableError
            corpus = await _retrieve_for_plan_generation(db, parsed, business_id)
            variant_set = await generate_plan_variants(
                parsed, business_name=req.business_name, description=req.description,
                corpus=corpus,
            )
        except Exception as e:
            variant_set = None
            print(f"[oneshot] plan variants skipped: {e}", flush=True)
        if variant_set and len(variant_set.variants) > 1:
            import uuid as _uuid
            group_id = body.variant_group_id or f"vgrp_{_uuid.uuid4().hex[:16]}"
            # Persist EVERY variant now, while they all still exist. By launch only
            # the chosen one is in hand, and the rejected ones are the comparison —
            # a plan Jane ranks first that clients keep declining is only visible if
            # the ones they declined were kept (CI-SPEC-01 §1.2).
            from .campaign_record import save_generated_variants

            dumped = [v.model_dump(mode="json") for v in variant_set.variants]
            await save_generated_variants(
                db, variant_group_id=group_id,
                brand_id=brand_ctx.get("brand_id", ""),
                business_id=business_id,
                variants=dumped,
                recommended_rank=next((v.get("rank") for v in dumped if v.get("recommended")), None),
            )
            return {"early_return": {
                "stage": "choose_plan_variant",
                "understood": parsed.model_dump(),
                "plan_variants": variant_set.model_dump(),
                "variant_group_id": group_id,
            }}
        # Only ever 0 or 1 genuinely distinct audience exists — nothing to choose
        # between, so fall straight through with Jane's own single read (unchanged
        # today's behaviour) rather than showing a pointless one-card "choice".
        await remember_audience(db, brand_ctx.get("brand_id"), body.thread_id, passed=True)

    # 2. Jane decides the platform + budget split, with her reasoning.
    result = plan_campaign(req, funded_amount_ngn=req.budget_ngn, total_funded_wallets_ngn=req.budget_ngn)
    if result.decision == PlanDecision.ADVISE:
        return _budget_advice(parsed, result.advice, stated_budget_ngn, fee_bypassed)
    plan = result.plan

    # Consultant's own reasoning (jane-strategy-extraction §7.6/§8) — state the geography
    # assumption back and flag any creative-fit concern, ahead of the deterministic
    # engine's mechanical why, so the client sees the strategist's voice first.
    consultant_notes = " ".join(filter(None, [
        parsed.stated_plan, parsed.intermediary_note, parsed.creative_fit_warning,
    ]))
    if consultant_notes:
        plan.explanation = f"{consultant_notes} {plan.explanation}"

    # 2.5. Where this campaign's taps land, frozen into the plan alongside the page:
    # the brand's WhatsApp chat (the default — number from the per-brand ads connection,
    # which step 1.6 guarantees is present for this goal), their website, or their
    # Instagram DMs. All three become one plain link (destination.py); the adapters
    # only ever see that link.
    wa_number = ads_conn["whatsapp_number"]
    destination_link = build_link(
        destination_type,
        whatsapp_number=wa_number or brand_destination["whatsapp_number"],
        website_url=brand_destination["website_url"],
        instagram_username=brand_destination["instagram_username"],
        custom_url=brand_destination["custom_url"],
    )
    destination_cta = brand_destination["destination_cta"]
    # NOT gated here: if there's no usable destination yet, Jane asks for one in the
    # conversation at step 3.9 (choose_destination) rather than dead-ending the build.

    if budget_estimate:
        plan.explanation = (
            f"Based on similar campaigns costing about ₦{budget_estimate['price_per_conversation_ngn']:,.0f} "
            f"per conversation, ₦{budget_estimate['estimated_budget_ngn']:,.0f} should get you around "
            f"{budget_estimate['desired_conversions']} conversations. {plan.explanation}"
        )
        price_per_conversation = budget_estimate["price_per_conversation_ngn"]
    else:
        # Forward-looking estimate (PRD §3.3) — the user gave a budget directly, so
        # show what it should buy too, using this business's own real per-conversation
        # price. ALWAYS an estimate, never a promise — never used to gate anything.
        from .wallet import WalletService
        from .store import MongoWalletStore

        wallet = WalletService(MongoWalletStore(db))
        trailing_cost = await wallet.trailing_cost_per_conversation(business_id)
        price_per_conversation = WalletService.price_conversation(trailing_cost)
    plan.estimated_conversations = max(1, round(req.budget_ngn / price_per_conversation))

    # TikTok has a live adapter now, but only actually usable once real Marketing
    # API credentials exist (staging/prod both start with these empty — a TikTok
    # for Business + Marketing API app approval is a real, external, days-to-weeks
    # process, not something flipped on by a deploy). Route to TikTok only when
    # Jane herself picked it AND credentials are configured; otherwise force Meta
    # exactly as before. Google is still pending — no live adapter wired into this
    # launch path yet. Jane's original recommendation is always surfaced in the
    # response for transparency, regardless of what actually launches.
    jane_platforms = [p.platform.value for p in plan.platforms]
    # tiktok_ready computed earlier (step 0), reused here — single source of truth.

    # Google Search: when the client asks for it, when it's the only platform this
    # brand has connected, or when Jane herself picked Search and the brand's
    # Google Ads account is linked. A budget too small for Search is said plainly
    # when Google was asked for (or is all there is); when it was only Jane's own
    # pick, she quietly uses Instagram/Facebook instead, as she always did.
    # google_only excludes tiktok_preferred (see step 0) but guarded here too —
    # a TikTok-preferred request must never fall into the Google branch just
    # because there's no Meta Page.
    wants_google = body.preferred_platform == "google"
    google_budget_warning = ""
    from .adapters.google_visual import PLACEMENT_LABELS, normalize_placement
    google_placement = normalize_placement(body.google_placement)
    jane_picked_google = bool(plan.platforms) and all(p.platform == Platform.GOOGLE for p in plan.platforms)
    use_google = False
    # The client choosing Instagram & Facebook by name outranks Jane leaning to Search:
    # the plan used to switch to Google under a selected Meta toggle. Live-reported.
    meta_chosen = body.preferred_platform == "meta"
    if wants_google or (google_only and not tiktok_preferred) or (
            jane_picked_google and google_ready and not tiktok_preferred and not meta_chosen):
        if not google_ready:
            return {"early_return": {"stage": "google_not_connected", "understood": parsed.model_dump(),
                    "question": google_not_ready_reason}}
        google_plan = apply_platform_override(plan, [Platform.GOOGLE])
        too_low = (google_flow.budget_too_low(google_plan.platforms[0].budget_ngn, google_plan.platforms[0].days)
                   if google_placement == "search" else None)
        below_minimum = google_flow.below_placement_minimum(
            google_placement, google_plan.platforms[0].budget_ngn, google_plan.platforms[0].days)
        if below_minimum:
            # Google itself refuses these, so there is nothing to go ahead with.
            return {"early_return": {"stage": "google_budget_too_low", "understood": parsed.model_dump(),
                    "question": below_minimum}}
        if too_low and (wants_google or (google_only and not tiktok_preferred)):
            # Asked for Google by name: their call. A small budget still runs
            # (a test, a trial) — Jane says what to expect in the plan instead
            # of refusing and repeating herself.
            google_budget_warning = google_flow.budget_too_low_warning(
                google_plan.platforms[0].budget_ngn, google_plan.platforms[0].days)
            google_plan.trace.append(f"google budget below useful level, kept at owner's request: {too_low}")
            use_google = True
        else:
            use_google = not too_low

    if use_google:
        plan = google_plan
        forced_to_meta = False
    elif body.preferred_platform == "tiktok":
        # Explicit "give me TikTok" request (MetaLaunchFromMessageBody.
        # preferred_platform) — purely additive on top of Jane's own silent
        # pick below; does not touch the Meta routing/gating in the else
        # branch at all. jane_platforms above still reflects what Jane
        # would have picked on her own, for the same transparency the
        # forced_to_meta banner already gives.
        if not tiktok_ready:
            return {"early_return": {"stage": "tiktok_not_configured", "understood": parsed.model_dump(),
                    "question": "TikTok Ads isn't connected yet — try again shortly, or drop the TikTok "
                                 "request and I'll use what's available."}}
        # The real video-or-not check happens further down, once the ACTUAL
        # creative is built (creative.is_video) — plan.creative.has_video here
        # is still only the NL parser's guess from the free-text message,
        # exactly the same "guessed BEFORE the user actually chose upload/
        # generate" gap the explanation-text patch below already works around
        # for a different field. Checking it here rejected a real uploaded
        # video every time, because parsing "promote my face oil" obviously
        # never says "video" — confirmed live 2026-09-17.
        plan = apply_platform_override(plan, [Platform.TIKTOK])
        forced_to_meta = False
    else:
        # "meta" is the client choosing Instagram & Facebook by name: Jane's own
        # leaning towards TikTok no longer overrides it.
        jane_picked_tiktok = (any(p.platform == Platform.TIKTOK for p in plan.platforms)
                              and body.preferred_platform != "meta")
        if jane_picked_tiktok and tiktok_ready:
            plan = keep_only_platform(plan, Platform.TIKTOK)
            forced_to_meta = False
        else:
            forced_to_meta = not any(p.platform == Platform.META for p in plan.platforms)
            if forced_to_meta:
                plan = apply_platform_override(plan, [Platform.META])
            else:
                plan = keep_only_platform(plan, Platform.META)

    if body.preferred_platform in ("meta", "tiktok", "google"):
        plan = as_client_choice(plan)
    named_areas = client_named_areas(parsed)
    if named_areas:
        plan.explanation = re.sub(r"you're targeting [^.]*\.",
                                  f"you're targeting {_listed_areas(named_areas)}.", plan.explanation)

    # The duration the client asked for, wherever they said it. The planner otherwise
    # picks one from the budget alone, so "for 2 days" was silently ignored.
    # Same multi-platform override reasoning as budget_ngn_override above — an
    # explicit number from the frontend wins over the text-parsed guess.
    from . import concepts as concepts_mod
    asked_days = body.days_override or concepts_mod.stated_days(body.message)
    if asked_days:
        for p in plan.platforms:
            floor = (max(C.HARD_FLOOR_DAILY_NGN.get(p.platform.value, 0), C.MIN_DAILY_SPEND_NGN)
                     if p.platform == Platform.META else C.HARD_FLOOR_DAILY_NGN.get(p.platform.value, 0))
            p.days = concepts_mod.days_for_budget(asked_days, p.budget_ngn, floor)

    # 3. Geo refinement — prefer the consultant's own §7 judgment (which of own-radius/
    # watering-hole/mixed/non-local, and which named pockets), validated by real
    # geocoding; fall back to the legacy heuristic if the consultant didn't set one
    # (e.g. no city given at all). Best-effort — never blocks planning.
    #
    # A selected audience-plan variant carries its OWN named pockets (spec §8:
    # plan.geo_pockets → brief ZONE A) — a different audience within the same city
    # can legitimately mean different areas (e.g. developers near active
    # construction sites vs. homeowners in new estates). Override the consultant's
    # areas with the variant's when one was selected; the geo MODE (own_radius/
    # watering_hole/mixed) is still Jane's own read, not something a variant changes.
    geo_areas = parsed.geo_areas
    if selected_variant and selected_variant.geo_pockets and not client_named_areas(parsed):
        geo_areas = [{"name": name, "reason": selected_variant.trigger} for name in selected_variant.geo_pockets]
    # A place the client named inside their OWN audience outranks everything above it:
    # they typed it as the answer to "who should this target", so it is this campaign's
    # geography. Matched in CODE, not left to the consultant — live-observed picking
    # Ikeja (from the earlier brief) over the Lekki the client had just typed, and
    # explaining itself as "focusing on Ikeja since it's specified as the budget
    # location". An unknown place matches nothing and the consultant's read stands.
    if own_audience:
        from .geo import place_named_in
        stated_place = place_named_in(own_audience)
        if stated_place:
            geo_areas = [{"name": stated_place,
                          "reason": "the area you named in the audience you specified"}]
    geo_dump = None
    try:
        if getattr(parsed, "whole_area", False) and parsed.city and not (
                own_audience and geo_areas is not parsed.geo_areas):
            from .geo import GeoMode, whole_area_plan
            mode = parsed.geo_mode if parsed.geo_mode in {m.value for m in GeoMode} else "watering_hole"
            plan.geo = whole_area_plan(parsed.city, GeoMode(mode))
            geo_dump = plan.geo.model_dump()
        elif parsed.geo_mode:
            from .geo import geo_plan_from_named_areas
            geo_plan = await geo_plan_from_named_areas(
                parsed.geo_mode, parsed.city, geo_areas, parsed.geo_explanation,
            )
            if geo_plan is not None:   # None for non_local — no geography to attach
                plan.geo = geo_plan
                geo_dump = geo_plan.model_dump()
        elif parsed.city:
            from .geo import geo_for_request
            geo_plan = await geo_for_request(req.business_name, req.category, parsed.city, req.goal, req.description)
            plan.geo = geo_plan
            geo_dump = geo_plan.model_dump()
    except Exception as e:
        print(f"[oneshot] geo skipped: {e}", flush=True)

    # 3.5. Demographic/interest targeting — the audience this campaign actually runs
    # at, translated into what Meta's ad set accepts.
    # Live-reported: the real launched ad set always shipped broad (all ages, all
    # genders, no interests) regardless of this reasoning — it was computed and shown
    # in the plan card, never applied. Best-effort, same as geo above: unresolvable
    # text or an unreachable AI/Graph API just leaves this axis broad.
    #
    # Precedence, most specific first: what the CLIENT typed for this campaign beats a
    # variant they picked off a card, which beats the brand profile's standing answer.
    # The client's own words win outright — a business knows its customers better than
    # a generated variant does, which is the whole reason "none of these" exists.
    audience_text = (own_audience
                     or (selected_variant.audience_segment if selected_variant else "")
                     or brand_profile.get("target_audience", ""))
    # The client's own objective wins over the one Jane derived from the goal. Applied
    # to BOTH the campaign plan and its platform plans, because the adapter reads the
    # campaign's and the summary reads the platform's — leaving them to disagree is how
    # a card ends up describing a different campaign from the one that launches.
    # An explicit pick first, then the message itself. Someone who TYPES "awareness"
    # instead of tapping the card has chosen just as deliberately, and treating that as
    # ordinary prose left the objective to be inferred — the exact guesswork the picker
    # exists to remove. Only a message that IS an objective counts: "get me more sales
    # in Lekki" is a brief, not a choice, and coerce() returns None for it.
    chosen = objectives_coerce(body.objective) or objectives_coerce(body.message)
    if chosen:
        plan.objective = chosen
        plan.platforms = [p.model_copy(update={"objective": chosen}) for p in plan.platforms]
        # Stored only if it is valid FOR the objective just chosen: an action left over
        # from a different goal would otherwise ride along and be stated on the review
        # screen as though the client had chosen it for this campaign.
        from .objectives import coerce_action
        plan.desired_action = coerce_action(chosen, body.desired_action)

    try:
        from .audience_targeting import resolve_audience_targeting
        plan.audience_targeting = await resolve_audience_targeting(
            audience_text, settings.META_ADS_ACCESS_TOKEN,
        )
    except Exception as e:
        print(f"[oneshot] audience targeting skipped: {e}", flush=True)

    # service_area (creative brief spec) — the one place a location legitimately
    # belongs in customer-facing COPY, distinct from plan.geo/parsed.city which
    # ground targeting and image generation but must never leak into copy.
    service_area = service_area_from_geo(plan.geo, parsed.city)

    # 4. The ad creative — Jane generates it, or the caller supplies their own upload/draft.
    business_name = req.business_name or body.business_name or "Your Business"
    category = req.category or body.category
    user_id = brand_ctx.get("user_id", "")
    brand_id = brand_ctx.get("brand_id")

    # 3.9. Destination step — where a tap on this ad actually lands. Asked HERE, just
    # before the creative is built, because the answer changes the ad itself: the button
    # ("Send WhatsApp Message" vs "Shop Now") and the CTA baked into the generated image
    # both come from it, so choosing afterwards would mean regenerating. Same tappable
    # early-return shape as choose_creative_source directly below.
    #
    # Asked on EVERY campaign, before the ad is built. It was previously skipped for a
    # brand that already had a destination on file, on the reasoning that re-asking is
    # nagging — but the destination is a per-campaign decision, not a brand setting:
    # the same business runs one ad to WhatsApp and the next to a product page, and
    # silently reusing last time's answer ships an ad pointing somewhere they didn't
    # choose. The saved value is still the pre-filled default and `selected` marks it,
    # so a returning brand confirms in one tap rather than retyping anything.
    from .threads import destination_already_answered
    # Once per CAMPAIGN, not once per request: every later call in this build re-runs
    # the planner without a destination field, and asking on each of them looped the
    # conversation between this question and the image step.
    # An explicit destination_type on the request always wins over the flag: "ask"
    # means the client deliberately reopened the picker (a change-destination action),
    # and a concrete type was already saved above at step 1.65, before the variant
    # picker got a chance to return first — `brand_destination`/`destination_link`
    # here already reflect it.
    destination_settled = (
        not (body.destination_type or "").strip()
        and await destination_already_answered(db, brand_ctx.get("brand_id"), body.thread_id)
    )
    # A destination this campaign's GOAL cannot use (WhatsApp under Traffic) is not "settled"
    # however it got saved — the brand's default, or an answer given under a different goal.
    # Asking again here is what keeps the client from reaching a launch that refuses them.
    from .destination import allowed_for_objective, selected_for_objective
    destination_conflicts_with_goal = not allowed_for_objective(destination_type, plan.objective)
    if req.goal != Goal.FOLLOWERS and (not destination_settled or destination_conflicts_with_goal):
        from .destination import cta_choice_list, options_for_platform

        def _destination_prompt(error: str = "") -> dict:
            return {"early_return": {
                "stage": "choose_destination",
                "understood": parsed.model_dump(),
                "question": "Where should people who tap your ad end up?",
                # Pre-fill: what this brand already has on file, per option, so nobody
                # retypes their own number to change only the button.
                "destination_options": [
                    {**opt, "current": (_typed_website if opt["field"] == "website_url" and _typed_website
                                         else brand_destination.get(opt["field"], ""))}
                    for opt in options_for_platform(tiktok_preferred, plan.objective)
                ],
                "cta_choices": cta_choice_list(),
                "selected": {
                    "destination_type": selected_for_objective(
                        destination_type, plan.objective, tiktok_preferred).value,
                    "destination_cta": brand_destination["destination_cta"],
                },
                # Set when an answer came back unusable (a handle that isn't one, a
                # link that isn't a link) — the picker reopens with the reason.
                "error": error,
                # Jane's geography/audience call, same as choose_creative_source below:
                # confirmed back to the client before they commit, never silently decided.
                "explanation": plan.explanation,
            }}

        # Answered on THIS request (saved already at step 1.65) → proceed. Anything
        # else (blank, or an explicit "ask") → put the question, whatever the brand
        # has stored.
        if requested_destination in ("", "ask") or not destination_link or destination_conflicts_with_goal:
            if destination_conflicts_with_goal and requested_destination not in ("", "ask"):
                return _destination_prompt(
                    f"A {plan.objective.value} campaign can't send people to "
                    f"{destination_type.value.replace('_', ' ')} — pick one of these instead.")
            return _destination_prompt(
                "Your ads don't have a destination yet — pick one and this campaign is "
                "ready to build." if requested_destination not in ("", "ask") else ""
            )

    # Image-selection step (PRD §2): don't silently generate once budget is set — ask the
    # user how to source the image (upload their own / pick a past post / let Jane generate).
    # Only when the caller hasn't already chosen ("ask"); a concrete source skips through.
    # (Not for Google: a Search ad is text, so there is no image to choose.)
    if body.creative_source == "ask" and not (use_google and google_placement == "search"):
        from .creative import list_recent_drafts
        drafts = await list_recent_drafts(user_id, db, brand_id, limit=6) if user_id else []
        return {"early_return": {
            "stage": "choose_creative_source",
            "understood": parsed.model_dump(),
            "creative_options": {"can_generate": True, "drafts": drafts,
                                 "max_concepts": _concepts_allowed(
                                     plan, plan.platforms[0].platform.value if plan.platforms else "")},
            # Jane's geography/audience call (stated_plan, jane-strategy-extraction §7.6) is
            # REQUIRED to be confirmed back to the client, never silently decided — this was
            # being computed into plan.explanation but never reaching the client at this step,
            # the exact point they'd otherwise see it before committing to an image.
            "explanation": plan.explanation,
        }}

    # A selected audience-plan variant's own phrasing drives Zone A/B here (spec §8)
    # instead of the brand's generic target_audience — empty when no variant was
    # selected, which is a no-op fallback to today's existing behaviour.
    # The client's OWN typed audience outranks both, same precedence as the Meta
    # targeting above: the ad's words must describe the people it actually targets.
    variant_segment = own_audience or (selected_variant.audience_segment if selected_variant else "")
    variant_who_its_for = selected_variant.who_its_for if selected_variant else ""
    # The variant's own named areas are real targeting parameters (Zone A), just like
    # geo_areas above — equally forbidden from appearing in copy. Live-confirmed leak:
    # these reached Meta's real targeting but were never passed into the creative
    # functions at all, so the leakage check had no way to catch them.
    variant_geo_pockets = ((client_named_areas(parsed) or selected_variant.geo_pockets)
                           if selected_variant else None)

    # By this point plan.platforms has already been narrowed to a single platform
    # above (either forced to [Platform.TIKTOK] or [Platform.META] — never mixed,
    # see the routing block a few dozen lines up), so this reliably tells the
    # creative step which platform the campaign is actually launching on. Without
    # this, every creative function defaulted to Meta/Instagram framing regardless
    # of the platform decision made above it — a TikTok campaign's ad copy still
    # read like a Meta feed ad and its image brief still asked for a staged
    # brand photoshoot instead of native, phone-shot-feeling creative.
    creative_platform = plan.platforms[0].platform.value if plan.platforms else Platform.META.value
    # Display / YouTube & Discover / Everywhere carry a picture, like a feed ad: the
    # picture and copy are made the feed-ad way. Only Search is text-only.
    google_visual = creative_platform == Platform.GOOGLE.value and google_placement != "search"
    copy_platform = Platform.META.value if google_visual else creative_platform
    # The budget is how the ad runs, never a price to print on it. The message carries
    # the whole conversation, so "₦14,000 for 2 days" reached the writer as an offer.
    from .creative_paths import without_budget
    creative_brief = without_budget(req.description, parsed.budget_ngn)

    if creative_platform == Platform.GOOGLE.value and not google_visual:
        # A Search ad is text: Jane writes it in the brand's voice and nothing is
        # generated, so no upload is needed and no content credit is spent.
        creative = await search_ad_creative(
            business_name, category, req.goal.value, req.description,
            user_id=user_id, db=db, brand_id=brand_id, city=parsed.city,
            behaviour=plan.behaviour.value, service_area=service_area,
            audience_segment=variant_segment, who_its_for=variant_who_its_for,
            geo_pockets=variant_geo_pockets, destination_type=destination_type.value,
            destination_cta=destination_cta,
        )
    elif body.creative_source == "existing_post":
        from .creative import creative_from_existing_post
        creative = creative_from_existing_post(
            body.existing_post_platform, body.existing_post_id, body.reference_image_url,
            body.existing_post_caption, is_video=body.is_video,
            destination_type=destination_type.value, destination_cta=destination_cta)
    elif body.creative_source == "upload":
        creative = await creative_from_upload(
            business_name, category, body.reference_image_url, req.goal.value, creative_brief,
            user_id=user_id, db=db, brand_id=brand_id, is_video=body.is_video,
            city=parsed.city, service_area=service_area,
            audience_segment=variant_segment, who_its_for=variant_who_its_for,
            geo_pockets=variant_geo_pockets, destination_type=destination_type.value,
            destination_cta=destination_cta, asset_attestation=body.asset_attestation,
            vsg01_format_id=body.vsg01_format_id, day30_photo_url=body.reference_image_url_2 or None,
            platform=copy_platform,
        )
        extra_urls = [u for u in dict.fromkeys(body.extra_image_urls) if u and u != body.reference_image_url]
        if extra_urls and not body.is_video and creative_platform == Platform.META.value and creative.image_url:
            # Each extra photo gets the same treatment as the first (copy written to match
            # it, and the same style), then runs as another ad beside it. A photo that
            # fails is left out rather than failing the whole plan.
            import asyncio
            from . import concepts as concepts_mod
            from .models import AdCreative
            extra_urls = extra_urls[:concepts_mod.MAX_ADS - 1]
            results = await asyncio.gather(*[
                creative_from_upload(
                    business_name, category, url, req.goal.value, creative_brief,
                    user_id=user_id, db=db, brand_id=brand_id, is_video=False,
                    city=parsed.city, service_area=service_area,
                    audience_segment=variant_segment, who_its_for=variant_who_its_for,
                    geo_pockets=variant_geo_pockets, destination_type=destination_type.value,
                    destination_cta=destination_cta, asset_attestation=body.asset_attestation,
                    vsg01_format_id=body.vsg01_format_id, platform=copy_platform,
                ) for url in extra_urls
            ], return_exceptions=True)
            extras = [r for r in results if isinstance(r, AdCreative) and r.image_url and not r.is_video]
            for i, r in enumerate(results):
                if not isinstance(r, AdCreative):
                    print(f"[upload] extra photo {i + 2} skipped for {business_id}: {r}", flush=True)
            if extras:
                creative.concept = creative.concept or "photo-1"
                for i, ad in enumerate(extras, start=2):
                    ad.concept = f"photo-{i}"
                plan.concepts = extras
    elif body.creative_source == "recomposite":
        creative = await creative_from_recomposite(
            business_name, category, body.reference_image_url, req.goal.value, creative_brief,
            user_id=user_id, db=db, brand_id=brand_id,
            city=parsed.city, service_area=service_area,
            audience_segment=variant_segment, who_its_for=variant_who_its_for,
            geo_pockets=variant_geo_pockets, destination_type=destination_type.value,
            destination_cta=destination_cta, asset_attestation=body.asset_attestation,
            vsg01_format_id=body.vsg01_format_id, platform=copy_platform,
        )
    elif body.creative_source == "draft":
        creative = await creative_from_draft(
            business_name, category, body.draft_id, user_id, db,
            goal=req.goal.value, brand_id=brand_id,
            city=parsed.city, service_area=service_area,
            audience_segment=variant_segment, who_its_for=variant_who_its_for,
            geo_pockets=variant_geo_pockets, destination_type=destination_type.value,
            destination_cta=destination_cta, platform=copy_platform,
        )
        if creative is None:
            raise HTTPException(status_code=404, detail="Draft not found or has no image")
    elif body.creative_source == "preview":
        creative = await _preview_creative(db, brand_ctx, body.preview_id, plan, creative_platform,
                                           destination_type, destination_cta)
    elif body.reuse_image_url:
        # Refinement of an existing plan (e.g. "target lagos and abuja", "make it ₦10k") —
        # keep the image from the prior plan. Copy is still rewritten to match any changed
        # brief, but no image is generated, so no content credit is spent.
        creative = await creative_from_upload(
            business_name, category, body.reuse_image_url, req.goal.value, creative_brief,
            user_id=user_id, db=db, brand_id=brand_id, is_video=False,
            city=parsed.city, service_area=service_area,
            audience_segment=variant_segment, who_its_for=variant_who_its_for,
            geo_pockets=variant_geo_pockets, destination_type=destination_type.value,
            destination_cta=destination_cta, platform=copy_platform,
        )
    else:
        # AI generation is the one creative path that costs a content credit — an
        # uploaded photo/video or a reused draft (PRD §5.1) doesn't touch this at all.
        from app.services.CreditService import credit_service

        from . import ad_image_billing
        # The balance must cover the ad: the picked style's price once ad image billing is on (else the
        # flat 1 credit). When Jane chooses, she leaves out styles the balance can't pay for.
        _needed = ad_image_billing.credits_needed(body.vsg01_format_id)
        if not await credit_service.check_sufficient_credits(user_id, required=_needed):
            raise HTTPException(
                status_code=402,
                detail=(f"This style takes {_needed} content credits — top up, or pick another style."
                        if _needed > 1 else
                        "You're out of content credits — top up to generate a new ad image, or upload your own photo/video instead."),
            )
        _unaffordable: list[str] = []
        if ad_image_billing.mode() == "on":  # also covers a fallback from a picked style
            _wallet = await credit_service.get_user_wallet(user_id)
            _unaffordable = ad_image_billing.styles_costing_more_than(_wallet.credits_remaining if _wallet else 0)
        n_concepts = min(max(1, body.concepts), _concepts_allowed(plan, creative_platform))
        if n_concepts > 1 and not await credit_service.check_sufficient_credits(user_id, required=n_concepts):
            raise HTTPException(
                status_code=402,
                detail=f"Testing {n_concepts} ideas takes {n_concepts} content credits — top up, "
                       "or test one idea instead.",
            )

        async def _one(angle: str = ""):
            return await generate_ad_creative(
                business_name, category, req.goal.value,
                concepts_mod.brief_for(creative_brief, angle) if angle else creative_brief,
                image_layout=concepts_mod.layout_for(angle),
                user_id=user_id, db=db, brand_id=brand_id, city=parsed.city,
                behaviour=plan.behaviour.value, service_area=service_area,
                audience_segment=variant_segment, who_its_for=variant_who_its_for,
                geo_pockets=variant_geo_pockets, destination_type=destination_type.value,
                destination_cta=destination_cta,
                # Drives creative-stage retrieval; without it budget is 0, retrieval
                # bails early, and the ad ships with corpus_coverage="none".
                budget_ngn=float(parsed.budget_ngn or 0),
                vsg01_format_id=None if angle else body.vsg01_format_id, platform=copy_platform,
                exclude_format_ids=_unaffordable or None,
            )

        from app.utils.image_usage import counting as _counting_images
        from . import ad_image_billing
        with _counting_images() as _image_calls:
            if n_concepts > 1:
                # The first ad now; the page adds the rest through POST /plan/{id}/ads.
                first_angle = concepts_mod.ANGLES[0][0]
                creative = await _one(first_angle)
                creative.concept = first_angle
                plan.concepts_wanted = n_concepts
            else:
                creative = await _one()
        if creative.image_url:
            # "reason" is a strict Literal on CreditTransaction — "campaign_generation"
            # (the function's own default) is the closest existing match. The amount is the flat 1
            # credit unless ad image billing is "on" (then the style's price — ad_image_billing.py).
            _charged = ad_image_billing.credits_to_charge(creative.vsg01_format_id)
            await credit_service.deduct_credit(user_id, campaign_id=business_id, reason="campaign_generation",
                                               amount=_charged)
            await ad_image_billing.record(
                db, user_id=user_id, brand_id=brand_ctx.get("brand_id"), campaign_id=business_id,
                format_id=creative.vsg01_format_id, image_calls=_image_calls.n, charged=_charged)
    if (not creative.headline) if (creative_platform == Platform.GOOGLE.value and not google_visual) \
            else (not creative.image_url):
        # Empty creative almost always means the image/copy model failed (often the
        # same quota/outage that breaks parsing), so give the same clear message.
        raise HTTPException(status_code=503, detail=_AI_DIFFICULTIES)

    if google_visual and body.creative_source == "upload":
        # Google video ads (google_video.py): a pasted YouTube video runs by its id; an uploaded
        # video starts its trip to YouTube now, so it's ready (or nearly) by the time of launch.
        if body.youtube_video_id:
            from . import google_video
            creative.youtube_video_id = google_video.youtube_id(body.youtube_video_id)
        creative.video_still_url = body.video_still_url or creative.video_still_url
        if creative.is_video and not creative.youtube_video_id:
            try:
                from . import google_flow, google_video
                _adapter, _ = await google_flow.adapter_for_launch(db, brand_ctx)
                _up = await google_video.prepare(db, _adapter, creative.image_url, creative.headline or business_name)
                print(f"[google_video] plan {business_id}: video upload {_up.get('upload_id')} "
                      f"is {_up.get('status')}", flush=True)
            except Exception as e:   # the launch tries again; never fail a plan over this
                print(f"[google_video] early upload not started: {e!r}", flush=True)

    if creative_prov:
        from .creative_paths import disclose
        creative.provenance = creative_prov
        creative.primary_text = disclose(creative.primary_text, creative_prov)

    # plan.explanation's "you have photos"/"video" phrase (decision_engine._explain) was
    # written from the NL-guessed has_video BEFORE the user actually chose upload/generate
    # here — a real upload of a video left it stuck saying "you have photos". Patch it now
    # that the real creative kind is known.
    if creative.is_video and "you have video" not in plan.explanation:
        plan.explanation = (
            plan.explanation
            .replace("you have photos", "you have video")
            .replace("no creative is needed for search", "you have video")
        )
    elif not creative.is_video:
        plan.explanation = plan.explanation.replace("you have video", "you have photos")

    # TikTok's real video-or-not requirement, checked here (not up at the
    # platform-decision point) for the exact same reason the explanation-text
    # patch above exists: creative.is_video only reflects reality once the
    # ACTUAL creative_source (upload/generate/draft/reuse) has run — checking
    # any earlier value meant a genuinely uploaded video still got rejected,
    # because the free-text message parse has no way to know about it.
    # No-op for a Meta-bound plan.
    #
    # A TikTok Carousel Ad (2+ photos) is the other real way in — TikTok has no
    # single-static-image ad unit at all, so "attach one more photo" is a genuine
    # alternative to shooting a video, not a downgrade. body.carousel_image_urls
    # carries those, kept separate from reference_image_url/is_video above.
    has_carousel = len(body.carousel_image_urls) >= 2
    if any(p.platform == Platform.TIKTOK for p in plan.platforms) and not creative.is_video and not has_carousel:
        return {"early_return": {"stage": "tiktok_needs_video", "understood": parsed.model_dump(),
                "question": "TikTok needs either a video, or at least 2 photos for a carousel ad. "
                             "Attach one of those for this campaign, then ask for TikTok again."}}
    if has_carousel:
        creative.carousel_image_urls = body.carousel_image_urls

    # 4.5. Policy gate — one bad ad can suspend the whole pooled ad account, so this
    # runs before a plan is ever shown as ready, not just right before launch.
    # BLOCK severity aborts with the specific guidance; WARN-only violations are
    # logged but don't stop planning (re-checked again at commit in /plan/{id}/launch).
    policy_result = review_ad_creative(creative.headline, creative.primary_text, platform=creative_platform)
    blocking = [v for v in policy_result.violations if v.severity == Severity.BLOCK]
    if blocking:
        raise HTTPException(
            status_code=400,
            detail=f"Can't use this creative — {blocking[0].guidance}",
        )
    # Another concept that fails policy is dropped rather than failing the whole plan.
    plan.concepts = [c for c in plan.concepts if not any(
        v.severity == Severity.BLOCK
        for v in review_ad_creative(c.headline, c.primary_text, platform=creative_platform).violations)]
    for v in policy_result.violations:
        print(f"[policy] WARN on plan for {business_id}: {v.category} — matched '{v.matched_text}'", flush=True)

    # 4.6. Creative-fit pushback (creative brief spec §6.2/§9) — the user brought their
    # own upload/draft/recomposited photo, but Jane judges this business would clearly
    # do better as video. Never silently accept or silently downgrade: surface a real
    # tappable choice (Case 3 style, same early-return shape as choose_creative_source),
    # with the shoot script already written so "use it" has something concrete to show.
    # GENERATE doesn't need this gate — there's no user-supplied media to reconcile
    # against; it just gets the existing passive nudge below.
    if (body.creative_source in ("upload", "draft", "recomposite")
            and creative.video_recommendation and not body.ignore_creative_fit_pushback):
        pushback_script = None
        try:
            pushback_script = await write_shoot_script(
                business_name, category, req.goal.value, creative.video_recommendation,
                req.description, await get_brand_context(user_id, db, brand_id) if user_id else {},
            )
        except Exception as e:
            print(f"[oneshot] pushback shoot script skipped: {e}", flush=True)
        return {"early_return": {
            "stage": "creative_fit_pushback",
            "understood": parsed.model_dump(),
            "reason": creative.video_recommendation,
            "options": ["keep_as_is", "use_script", "reconsider"],
            "shoot_script": (pushback_script.model_dump()
                             if pushback_script and pushback_script.shots else None),
            "creative_preview": {
                "headline": creative.headline, "primary_text": creative.primary_text,
                "image_url": creative.image_url,
            },
        }}

    plan.page_id = page_id
    if creative_platform == Platform.GOOGLE.value:
        # What the keywords are derived from at launch, and where to target.
        brand_look = await get_brand_context(user_id, db, brand_id) if google_visual else {}
        plan.google_keyword_context = {"category": category or business_name,
                                       "description": req.description, "geo": parsed.city or req.geo or "",
                                       "placement": google_placement,
                                       "billing": await google_flow.get_mode(db, brand_id),
                                       "business_name": business_name,
                                       "logo_url": brand_look.get("logo_url") or "",
                                       "brand_color": (brand_look.get("brand_colors") or [""])[0],
                                       # the owner went ahead with a budget below Search's useful level
                                       "low_budget_ok": bool(google_budget_warning)}
    plan.whatsapp_number = wa_number
    plan.destination_type = destination_type.value
    plan.destination_link = destination_link
    plan.destination_cta = destination_cta
    plan.campaign_group_id = body.campaign_group_id
    plan.creative = creative
    if creative.video_recommendation:
        # Path C (PRD §4.1): gpt-image-1 can't shoot the recommended video itself, so
        # hand the user a phone-filmable script instead of just a suggestion — film
        # it, upload it (POST /creative/upload), then swap it into this plan via
        # POST /meta/plan/{plan_id}/creative before launching.
        try:
            plan.shoot_script = await write_shoot_script(
                business_name, category, req.goal.value, creative.video_recommendation,
                req.description, await get_brand_context(user_id, db, brand_id) if user_id else {},
            )
        except Exception as e:
            print(f"[oneshot] shoot script skipped: {e}", flush=True)
        nudge = (
            "Film this yourself and I'll turn it into your ad — see the shoot script."
            if plan.shoot_script and plan.shoot_script.shots
            else "You can upload a video instead before launching if you'd like."
        )
        plan.explanation = f"{plan.explanation} {creative.video_recommendation} {nudge}"

    # Tier C — the Jane Campaign Summary: every choice + its why, plus reach/click/lead
    # estimates. Reach comes from Meta's real delivery_estimate (best-effort; the summary
    # still renders without it). Never blocks the plan.
    summary_dump = None
    try:
        from .summary import build_campaign_summary
        from .adapters.meta import MetaAdPlatformAdapter

        estimate = None
        # get_delivery_estimate is a Meta-only capability (Meta's own Delivery
        # Estimate API) — TikTokAdsAdapter has no equivalent, so only attempt this
        # for a Meta-bound plan rather than failing every TikTok launch through
        # the except below for no reason.
        if plan.platforms and plan.platforms[0].platform == Platform.META:
            try:
                est_adapter = MetaAdPlatformAdapter(db, access_token=settings.META_ADS_ACCESS_TOKEN)
                # Reach the REAL audience: geo pins + Jane's resolved demographic/interest
                # read, the SAME conversion+merge the real launch uses (adapters/meta.py),
                # so the estimate shown here can never promise a tighter audience than
                # what actually launches.
                from .geo import meta_targeting_from_geo_named
                geo_targeting = await meta_targeting_from_geo_named(
                    plan.geo, region=(plan.geo.city if plan.geo else ""))
                targeting = {**geo_targeting, **plan.audience_targeting}

                # Measure the audience before it launches, and widen it if Meta says
                # it is too small to deliver to. Three tight pockets stacked against a
                # long interest list produced 38,600-45,400 people on a real campaign
                # — "very narrow" by Ads Manager's own warning, which still launches,
                # spends unevenly, and bills the client for the lesson.
                #
                # The widened audience is written back onto the PLAN, not just used
                # for the estimate: an estimate that quietly describes a different
                # audience from the one that launches is worse than no estimate.
                from .reach import widen_for_delivery

                city = plan.geo.city if plan.geo else ""
                wider_geo = None
                if city and (plan.geo and plan.geo.pins):
                    # The same geography minus the pockets — resolves to the city and
                    # then its state, exactly as a pinless plan already does.
                    from .models import GeoPlan
                    wider_geo = await meta_targeting_from_geo_named(
                        GeoPlan(mode=plan.geo.mode, city=city, pins=[]), region=city)

                plan_pins_before = list(plan.geo.pins) if plan.geo else []
                widened = await widen_for_delivery(
                    est_adapter, geo_targeting, plan.audience_targeting,
                    city=city, budget_label=f"\u20a6{req.budget_ngn:,.0f}",
                    wider_geo_targeting=wider_geo,
                )
                if widened["widened"]:
                    plan.audience_targeting = widened["audience_targeting"]
                    if widened["geo_targeting"] is not geo_targeting and plan.geo:
                        # The pockets were the thing that made it undeliverable, so
                        # they stop being the plan's geography too.
                        plan.geo = plan.geo.model_copy(update={"pins": [], "fallback_area": city})
                        # And the card is re-dumped from it. geo_dump is a snapshot
                        # taken when the geo plan was first built; leaving it behind
                        # showed the client three pockets on a plan that would launch
                        # Lagos-wide — the exact mismatch this widening exists to avoid.
                        geo_dump = plan.geo.model_dump(mode="json")
                    # Jane wrote her plan before the audience was measured, so her
                    # own sentence still promised the pockets. Restate it before the
                    # note lands under it, or the client reads "I'll focus on Victoria
                    # Island, Ikoyi and Lekki Phase 1" and believes it.
                    from .reach import restate_geography

                    dropped = [p.name for p in (plan_pins_before or [])]
                    plan.explanation = " ".join(
                        p for p in (restate_geography(plan.explanation, dropped, city),
                                    widened["note"]) if p)
                    plan.trace.append(f"audience widened for delivery: {widened['note']}")
                    print(f"[oneshot] {widened['note']}", flush=True)
                estimate = widened["estimate"]
            except Exception as e:
                print(f"[oneshot] delivery estimate skipped: {e}", flush=True)
        summary = build_campaign_summary(plan, req, price_per_result_ngn=price_per_conversation,
                                         delivery_estimate=estimate, audience_text=audience_text)
        summary_dump = summary.model_dump(mode="json")
        if google_budget_warning:
            summary_dump["budget_allocation"]["reason"] = google_budget_warning
    except Exception as e:
        print(f"[oneshot] summary skipped: {e}", flush=True)

    warnings: list[str] = []
    if _runs_on_meta(plan):
        from .preflight import meta_warnings
        warnings = await meta_warnings(plan)
    elif _runs_on_tiktok(plan) and plan.geo and (plan.geo.city or plan.geo.pins):
        # Was `elif plan.geo and (...)` with no platform check at all — "not
        # Meta" also matches Google, so a Google plan fell straight into this
        # branch and got TikTok's own location-targeting caveat attached to
        # it (confirmed live: a tester's Lagos-targeted plan landed on Google
        # Search and still showed "TikTok can only target all of Nigeria...
        # choose Instagram & Facebook instead" — nonsensical on a plan that
        # was never TikTok).
        from .preflight import tiktok_location_warning
        warnings = [tiktok_location_warning(plan.geo)]

    return _PlanBuildResult(
        business_id=business_id, req=req, plan=plan, jane_platforms=jane_platforms, warnings=warnings,
        forced_to_meta=forced_to_meta, geo_dump=geo_dump, understood=parsed.model_dump(),
        budget_estimate=budget_estimate, summary=summary_dump, thread_id=body.thread_id,
        audience_text=audience_text, variant_group_id=body.variant_group_id,
        selected_plan_variant=selected_variant.model_dump() if selected_variant else None,
        fee_bypassed=fee_bypassed,
    )


def _runs_on_meta(plan: CampaignPlan) -> bool:
    return bool(plan.platforms) and plan.platforms[0].platform == Platform.META


def _runs_on_tiktok(plan: CampaignPlan) -> bool:
    return bool(plan.platforms) and plan.platforms[0].platform == Platform.TIKTOK


def _tiktok_budget_too_low_message(budget_ngn: float) -> str:
    """"" when `budget_ngn` clears TikTok's own daily floor; otherwise what the client needs
    to state. TikTok pays no URI fee, so the floor applies to the stated budget as it is."""
    floor = C.HARD_FLOOR_DAILY_NGN["tiktok"]
    if budget_ngn >= floor:
        return ""
    return (f"TikTok needs a budget of at least ₦{floor:,.0f} to run. "
            f"What budget would you like to use?")


def _total_due_ngn(ad_spend_ngn: float, fee_bypassed: bool = False, fee_only: bool = False) -> float:
    """What the customer's wallet must cover for a campaign whose AD SPEND is
    `ad_spend_ngn` — which is the client's stated budget, since URI's fee was already
    taken out of it to arrive at that spend (constants.ad_spend_from_budget).

    ad_spend × AD_SPEND_MARKUP reconstructs the stated budget exactly, because the
    markup is derived from the same fee rate. Expressing it as a multiple of ad spend
    rather than just returning the stated budget keeps it in step with billing.py,
    which debits the wallet at ad_spend × markup as the campaign delivers — so the
    wallet empties precisely as Meta's budget is exhausted, with nothing left over and
    nothing uncollected.

    TEMP (2026-09-17, revert when real TikTok testing is done): `fee_bypassed` mirrors
    _PlanBuildResult.fee_bypassed — when true, `ad_spend_ngn` already IS the full
    stated budget (no fee was ever taken out of it), so the total due is exactly that,
    with no markup applied on top."""
    if fee_only:
        # Google in the brand's OWN account: Google bills their card for the ad
        # spend, so the wallet pays URI's fee alone — never the spend twice.
        return 0.0 if fee_bypassed else round(ad_spend_ngn * (C.AD_SPEND_MARKUP - 1), 2)
    if fee_bypassed:
        return round(ad_spend_ngn, 2)
    return round(ad_spend_ngn * C.AD_SPEND_MARKUP, 2)


def _google_own_billing(plan) -> bool:
    """A Google plan running in the brand's own Google Ads account (Google bills them)."""
    return bool(plan.platforms and plan.platforms[0].platform == Platform.GOOGLE
                and (plan.google_keyword_context or {}).get("billing") == "own")


async def _wallet_status(
    db: AsyncIOMotorDatabase, business_id: str, budget_ngn: float, fee_bypassed: bool = False,
    fee_only: bool = False,
) -> tuple[float, bool]:
    """(balance, sufficient) — the real Mongo-backed balance vs. the total due. Takes
    AD SPEND, so the total due comes back out as the client's stated budget."""
    from .store import MongoWalletStore
    from .wallet import WalletService

    wallet = WalletService(MongoWalletStore(db))
    balance = await wallet.get_balance(business_id)
    return balance, balance >= _total_due_ngn(budget_ngn, fee_bypassed, fee_only)


def _wallet_shortfall_message(balance: float, budget_ngn: float, fee_bypassed: bool = False,
                              fee_only: bool = False) -> str:
    """`budget_ngn` is AD SPEND; the client is told the one number that matters to
    them — the total leaving their wallet, which is the budget they stated. The fee is
    deliberately not itemised: it is inside that figure, not added to it."""
    due = _total_due_ngn(budget_ngn, fee_bypassed, fee_only)
    if fee_only:
        return (f"Your ad wallet has ₦{balance:,.0f} — top up ₦{(due - balance):,.0f} more before launching. "
                f"URI's fee for this campaign is ₦{due:,.0f}; Google bills your Google Ads account for the ad spend.")
    return (
        f"Your ad wallet has ₦{balance:,.0f} — top up ₦{(due - balance):,.0f} more "
        f"before launching. This campaign costs ₦{due:,.0f}."
    )


def _plan_response_dict(built: _PlanBuildResult) -> dict:
    """The `plan`+`creative` shape shared by every stage that returns a built plan
    (planned, launched) — kept in one place so the two endpoints can't drift apart."""
    plan = built.plan
    return {
        "plan": {
            "goal": plan.goal.value,
            "behaviour": plan.behaviour.value,
            "explanation": plan.explanation,
            "platforms": [p.model_dump(mode="json") for p in plan.platforms],
            "per_business_cap_ngn": plan.per_business_cap_ngn,
            "account_cap_ngn": plan.account_cap_ngn,
            "budget_tier": plan.budget_tier,
            "estimated_conversations": plan.estimated_conversations,
            # From the PLAN, falling back to the snapshot only when there is no geo
            # on it. geo_dump is taken when the geography is first resolved, and
            # anything that legitimately changes the plan's geography afterwards (the
            # delivery widening does) left the card describing the older one.
            "geo": (plan.geo.model_dump(mode="json") if plan.geo else built.geo_dump),
            "trace": plan.trace,
            # Google only: where it runs (placement), how it's paid (billing) and the
            # business name the ad shows — what the plan card's preview and labels read.
            "google_keyword_context": {
                k: (plan.google_keyword_context or {}).get(k, "")
                for k in ("placement", "billing", "business_name")
            } if plan.google_keyword_context else None,
        },
        "creative": plan.creative.model_dump(mode="json"),
        "concepts": [c.model_dump(mode="json") for c in plan.concepts],
        "ad_layout": plan.ad_layout,
        "ad_set_count": _ad_set_total(plan),
        "recommended_structure": _recommended_structure(plan),
        "concepts_wanted": plan.concepts_wanted,
        "can_split": bool(plan.platforms and _can_split_ads(plan)),
        "shoot_script": plan.shoot_script.model_dump(mode="json") if plan.shoot_script else None,
        "budget_estimate": built.budget_estimate,
        # So the review can show where leads land (and let the user catch a wrong
        # auto-adopted number/site/handle before launch).
        "whatsapp_number": plan.whatsapp_number,
        "destination_type": plan.destination_type,
        "destination_link": plan.destination_link,
        "destination_cta": plan.destination_cta,
        # Tier C — the structured, explained summary (each choice + its why + estimates).
        "summary": built.summary,
        # Multi-Plan Audience Variants — which audience this specific build used, and
        # the group tag linking it to any sibling builds from the same variant choice
        # (spec §7 — one creative per selected plan, shown/launched as a set).
        "variant_group_id": built.variant_group_id,
        "audience_text": built.audience_text,
        "selected_plan_variant": built.selected_plan_variant,
        "warnings": built.warnings,
    }


async def _do_launch(built: _PlanBuildResult, body_message: str, body_business_name: str, brand_ctx: dict, db: AsyncIOMotorDatabase) -> dict:
    """The actual platform launch + campaign-record enrichment — shared by the
    one-shot endpoint and /meta/plan/{id}/launch, both of which have already done
    their own wallet-gate check by the time they call this. Dispatches by
    plan.platforms[0].platform — Meta unless Jane picked TikTok AND TikTok
    credentials are configured (see the forcing logic in _build_campaign_plan)."""
    from app.core.config import settings
    from .adapters.meta import MetaAdPlatformAdapter, MetaAPIError
    from .adapters.tiktok import TikTokAdsAdapter, TikTokAdsAPIError, _video_thumbnail_url
    from .wallet import WalletService
    from .store import MongoWalletStore

    plan, req, business_id = built.plan, built.req, built.business_id
    wallet = WalletService(MongoWalletStore(db))
    auth = await wallet.authorization_for(business_id, total_funded_wallets_ngn=req.budget_ngn)

    from . import google_flow
    from .adapters.google import LowClicksWarning

    launch_platform = plan.platforms[0].platform if plan.platforms else Platform.META
    is_tiktok = launch_platform == Platform.TIKTOK
    is_google = launch_platform == Platform.GOOGLE
    google_conn: dict = {}

    if is_google:
        # The brand's OWN Google Ads account, through the pre-flight gate (the link
        # is re-checked with Google right now) — never a shared account.
        adapter, google_conn = await google_flow.adapter_for_launch(db, brand_ctx)
    elif is_tiktok:
        adapter = TikTokAdsAdapter(db, advertiser_id=settings.TIKTOK_ADS_ADVERTISER_ID, access_token=settings.TIKTOK_ADS_ACCESS_TOKEN)
    else:
        adapter = MetaAdPlatformAdapter(db, access_token=settings.META_ADS_ACCESS_TOKEN)
    from .google_video import VideoFailed, VideoNotReady
    try:
        launch = await adapter.launch_campaign(plan, auth)
    except LowClicksWarning as e:
        raise HTTPException(status_code=400, detail=str(e))
    except VideoNotReady as e:
        # Still being processed by YouTube: the page waits and launches again (WizardReviewStep).
        raise HTTPException(status_code=409, detail=str(e))
    except VideoFailed as e:
        raise HTTPException(status_code=400, detail=str(e))
    except google_flow.GoogleAdsAPIError as e:
        google_flow.raise_http(e)
    except TikTokAdsAPIError as e:
        _raise_http_for_tiktok_error(e)
    except MetaAPIError as e:
        _raise_http_for_meta_error(e)
    except (ValueError, NotImplementedError) as e:
        raise HTTPException(status_code=400, detail=str(e))

    campaign_collection = (google_flow.GOOGLE_CAMPAIGNS if is_google
                           else "jane_ads_tiktok_campaigns" if is_tiktok else "jane_ads_meta_campaigns")
    # TikTok-only (see tiktok_media.extract_poster_frame docstring): for a video ad,
    # plan.creative.image_url IS the raw .mp4 URL, which the campaign list's
    # plain <img> tag can't render — swap in a locally-extracted poster frame
    # for display only, purely additive, leaves Meta's own image_url untouched.
    display_image_url = (
        await _video_thumbnail_url(plan.creative.image_url)
        if is_tiktok and plan.creative.is_video
        else plan.creative.image_url
    )
    # Enrich the stored campaign record with display fields so the campaign-list
    # view can render name/creative/budget without re-deriving them.
    await db[campaign_collection].update_one(
        {"campaign_id": launch.campaign_id},
        {"$set": {
            "brand_id": brand_ctx.get("brand_id"),
            "user_id": brand_ctx.get("user_id"),
            "display_name": req.business_name or body_business_name or "Campaign",
            "category": req.category,
            "headline": plan.creative.headline,
            "primary_text": plan.creative.primary_text,
            "image_url": display_image_url,
            "budget_ngn": req.budget_ngn,
            "goal": plan.goal.value,
            "city": req.geo,
            "message": body_message,
            "thread_id": built.thread_id,
            # Where this campaign's taps land — so "My Campaigns" can show the user
            # exactly where to find their conversations. whatsapp_number is absent on
            # legacy campaigns that predate wa.me routing (they went to the shared
            # Page's inbox); destination_* is absent on any campaign that predates
            # non-WhatsApp destinations, which were all WhatsApp by definition.
            "whatsapp_number": plan.whatsapp_number,
            "destination_type": plan.destination_type,
            "destination_link": plan.destination_link,
        }},
    )

    launch_note = (
        "Created DISABLE (paused) — zero spend. Review and activate from Campaign Manager to go live."
        if is_tiktok else
        "Created PAUSED — zero spend. Review and activate in Ads Manager to go live."
    )
    # Never a link into URI's own ad accounts — only into the brand's own Google one.
    ads_manager_url = ""
    if is_google:
        launch_note = ("Created paused — nothing is spent until you turn it on: Campaign Manager → "
                       "press ▶ on this campaign.")
        if (await google_flow.get_mode(db, brand_ctx.get("brand_id"))) == "own":
            ads_manager_url = google_flow.ads_url(google_conn.get("customer_id", ""))
    if launch.notes:
        launch_note = " ".join(p for p in [*launch.notes, launch_note or ""] if p)
    return {
        "stage": "launched",
        "understood": built.understood,
        "jane_recommended_platforms": built.jane_platforms,
        "forced_to_meta": built.forced_to_meta,
        **_plan_response_dict(built),
        "launch": {
            "campaign_id": launch.campaign_id,
            "ad_ids": launch.ad_ids,
            "page_id": plan.page_id,
            "status": "DISABLE" if is_tiktok else "PAUSED",
            "note": launch_note,
            "ads_manager_url": ads_manager_url,
            # Additive — status already implied this (DISABLE vs PAUSED) but a
            # named field is what the frontend actually needs for a platform
            # badge, not string-sniffing an unrelated status value.
            "platform": "google" if is_google else "tiktok" if is_tiktok else "meta",
        },
    }


async def _refund_undelivered_ad(brand_ctx: dict, business_id: str) -> None:
    from app.services.CreditService import credit_service
    try:
        await credit_service.refund_credit(brand_ctx.get("user_id") or "", campaign_id=business_id)
    except Exception as e:
        print(f"[credits] refund after dropped connection failed: {e}", flush=True)


def _ad_set_total(plan) -> int:
    from . import concepts as concepts_mod
    return concepts_mod.ad_set_total(1 + len(plan.concepts), plan.ad_layout, plan.ad_set_count)


def _recommended_structure(plan) -> Optional[dict]:
    """The PRD budget table's ads/ad sets for this plan's daily budget (Meta only)."""
    from . import concepts as concepts_mod
    if not plan.platforms or plan.platforms[0].platform != Platform.META:
        return None
    p = plan.platforms[0]
    return concepts_mod.budget_structure(p.budget_ngn / max(1, p.days))


def _can_split_ads(plan) -> bool:
    from . import concepts as concepts_mod
    p = plan.platforms[0]
    return concepts_mod.can_split(p.budget_ngn, p.days, 1 + len(plan.concepts))


def _concepts_allowed(plan, creative_platform: str) -> int:
    """How many ads Jane can make to test in one campaign. Meta only: they share one ad
    set by default, so a small budget can still test them."""
    from . import concepts as concepts_mod
    if creative_platform != Platform.META.value or not plan.platforms:
        return 1
    return concepts_mod.MAX_JANE_MADE


def _budget_advice(parsed, advice, stated_budget_ngn: float, fee_bypassed: bool) -> dict:
    """Tells the client about a too-small budget in the number they typed: what they
    stated, what's left for ads after the fee, and what to state instead."""
    if not fee_bypassed:
        floor = advice.suggested_min_ngn
        needed = C.budget_for_ad_spend(floor)
        fee = round(C.SERVICE_FEE_RATE * 100)
        advice = advice.model_copy(update={
            "suggested_min_ngn": needed,
            "reason": (f"₦{stated_budget_ngn:,.0f} leaves ₦{C.ad_spend_from_budget(stated_budget_ngn):,.0f} "
                       f"for your ads after URI's {fee}% service fee, and they need at least "
                       f"₦{floor:,.0f} "
                       f"to work properly. Make your budget at least ₦{needed:,.0f}."),
        })
    return {"early_return": {"stage": "advise", "understood": parsed.model_dump(),
            "advice": advice.model_dump(), "trace": advice.trace}}


@router.post("/meta/launch-from-message")
async def meta_launch_from_message(
    body: MetaLaunchFromMessageBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """The full one-shot flow: plain-English message → Jane understands it → decides
    the platform (with her reasoning) → generates a real branded ad creative → pushes
    a REAL campaign to Meta (created PAUSED, zero spend) → returns everything. For
    reviewing a plan before committing to Meta, use /meta/plan-from-message +
    /meta/plan/{id}/launch instead — this endpoint plans and launches in one call."""
    from . import launch_governance as gov

    await gov.require_launch_role(db, brand_ctx)
    built = await _build_campaign_plan(body, brand_ctx, db)
    if isinstance(built, dict):
        return built["early_return"]

    from . import brief as ads_brief
    checks = ads_brief.check_plan(built.plan.model_dump(mode="json"), built.req.model_dump(mode="json"),
                                  await ads_brief.load(db, brand_ctx.get("brand_id") or ""))
    blocks = ads_brief.unresolved_blocks(checks, allow_out_of_area=False)
    if blocks:
        raise HTTPException(status_code=400, detail=blocks[0]["message"])

    # Wallet gate — the ad wallet must actually have the money before anything
    # reaches Meta. Blocks with the exact shortfall rather than silently launching
    # a campaign whose real Meta daily budget got clamped to less than requested.
    own = _google_own_billing(built.plan)
    balance, sufficient = await _wallet_status(db, built.business_id, built.req.budget_ngn, built.fee_bypassed, own)
    if not sufficient:
        raise HTTPException(status_code=400,
                             detail=_wallet_shortfall_message(balance, built.req.budget_ngn, built.fee_bypassed, own))

    result = await _do_launch(built, body.message, body.business_name, brand_ctx, db)
    await gov.audit(db, brand_ctx.get("brand_id"), (result.get("launch") or {}).get("campaign_id", ""),
                    "campaign_published", brand_ctx.get("user_id") or "", status="paused", via="launch_from_message")
    return result


@router.post("/meta/plan-from-message")
async def meta_plan_from_message(
    body: MetaLaunchFromMessageBody,
    request: Request,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Plan-before-launch, step 1: understand the message, decide the platform,
    generate the creative — but never touch Meta. Returns a reviewable plan (persisted
    so it can be launched later, or just abandoned — 'save for later', nothing lost)
    plus an informational wallet check. Actually launching it is a separate, explicit
    call: POST /meta/plan/{plan_id}/launch."""
    import uuid
    from datetime import datetime, timedelta, timezone

    built = await _build_campaign_plan(body, brand_ctx, db)
    if isinstance(built, dict):
        return built["early_return"]
    # The connection dropped while the ad was being made, so nobody will ever see it.
    if built.plan.creative and built.plan.creative.source == "generate" and await request.is_disconnected():
        await _refund_undelivered_ad(brand_ctx, built.business_id)

    own_billing = _google_own_billing(built.plan)
    balance, sufficient = await _wallet_status(
        db, built.business_id, built.req.budget_ngn, built.fee_bypassed, own_billing)

    plan_id = f"plan_{uuid.uuid4().hex[:16]}"
    now = datetime.now(timezone.utc)
    # A rebuild in the same thread IS the client editing a plan-card line, so diff
    # this build against the previous one and accumulate what changed (§1.5). Doing it
    # here needs no UI change: whatever they edited, the next build carries it.
    if built.thread_id:
        from .campaign_record import record_plan_revision

        previous = await db["jane_ads_pending_plans"].find_one(
            {"thread_id": built.thread_id, "status": "pending"},
            {"_id": 0, "plan": 1, "req": 1},
            sort=[("created_at", -1)],
        )
        await record_plan_revision(
            db, thread_id=built.thread_id, brand_id=brand_ctx.get("brand_id", ""),
            previous=previous or {},
            current={"plan": built.plan.model_dump(mode="json"),
                     "req": built.req.model_dump(mode="json")},
            regeneration_reason=(body.regeneration_reason or "").strip(),
        )

    await db["jane_ads_pending_plans"].insert_one({
        "plan_id": plan_id,
        "business_id": built.business_id,
        "brand_id": brand_ctx.get("brand_id"),
        "user_id": brand_ctx.get("user_id"),
        "message": body.message,
        "business_name": body.business_name,
        "req": built.req.model_dump(mode="json"),
        "plan": built.plan.model_dump(mode="json"),
        "jane_platforms": built.jane_platforms,
        "forced_to_meta": built.forced_to_meta,
        "geo_dump": built.geo_dump,
        "understood": built.understood,
        "budget_estimate": built.budget_estimate,
        "summary": built.summary,
        "thread_id": built.thread_id,
        "variant_group_id": built.variant_group_id,
        "selected_plan_variant": built.selected_plan_variant,
        # TEMP (2026-09-17, revert when real TikTok testing is done): carried through
        # to the launch step below, which reloads this doc rather than built.
        "fee_bypassed": built.fee_bypassed,
        "status": "pending",
        "state_history": [{"state": "review", "at": now, "actor": brand_ctx.get("user_id") or ""}],
        "created_at": now,
        "expires_at": now + timedelta(days=7),
    })
    from . import launch_governance as gov
    await gov.audit(db, brand_ctx.get("brand_id"), "", "strategy_generated", brand_ctx.get("user_id") or "",
                    plan_id=plan_id, objective=built.plan.objective.value if built.plan.objective else "",
                    plan_variant=built.selected_plan_variant or "")

    return {
        "stage": "planned",
        "plan_id": plan_id,
        "understood": built.understood,
        "jane_recommended_platforms": built.jane_platforms,
        "forced_to_meta": built.forced_to_meta,
        **_plan_response_dict(built),
        "wallet": {
            "balance_ngn": balance,
            # `budget_ngn` here is AD SPEND (the stated budget less URI's fee) and is
            # NOT shown to the client — total_due_ngn is, and equals the budget they
            # stated. service_fee_ngn is deliberately gone: the fee sits inside the
            # stated budget now, so itemising it invited the old "+ service fee" line
            # that asked them to fund more than the number they gave.
            "budget_ngn": built.req.budget_ngn,
            "total_due_ngn": _total_due_ngn(built.req.budget_ngn, built.fee_bypassed, own_billing),
            "sufficient": sufficient,
            # Google in the brand's own account: the wallet pays URI's fee only and
            # Google bills their account for ad_spend_ngn. "" for everything else.
            "google_billing": ("own" if own_billing else "uri") if built.plan.platforms
            and built.plan.platforms[0].platform == Platform.GOOGLE else "",
            "ad_spend_ngn": built.req.budget_ngn,
        },
    }


class PlanCreativeUpdateBody(BaseModel):
    reference_image_url: str        # from POST /creative/upload — the user's own shot footage
    is_video: bool = True


@router.post("/meta/plan/{plan_id}/creative")
async def meta_plan_update_creative(
    plan_id: str,
    body: PlanCreativeUpdateBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Path C, step 2 — fold the user's own shot footage back into a pending plan
    before launch: Jane wrote the shoot script (see plan.shoot_script), the user
    filmed it and uploaded it via POST /creative/upload, and this swaps that media
    into the plan in place of the AI-generated photo. Copy/headline/CTA are kept —
    only the media and source change. Policy is re-checked again anyway at launch."""
    from .models import AdCreative, CreativeSource

    doc = await db["jane_ads_pending_plans"].find_one({"plan_id": plan_id})
    if not doc or doc.get("brand_id") != brand_ctx.get("brand_id"):
        raise HTTPException(status_code=404, detail="Plan not found")
    if doc["status"] != "pending":
        raise HTTPException(status_code=409, detail=f"This plan is already {doc['status']} — describe a new campaign to Jane to plan another.")
    if not body.reference_image_url:
        raise HTTPException(status_code=400, detail="reference_image_url is required — upload the footage via /creative/upload first.")

    plan = CampaignPlan.model_validate(doc["plan"])
    previous_image = plan.creative.image_url if plan.creative else ""
    plan.creative = AdCreative(
        image_url=body.reference_image_url,
        is_video=body.is_video,
        headline=plan.creative.headline,
        primary_text=plan.creative.primary_text,
        cta=plan.creative.cta,
        source=CreativeSource.UPLOAD,
        generated=True,
    )
    await db["jane_ads_pending_plans"].update_one(
        {"plan_id": plan_id}, {"$set": {"plan": plan.model_dump(mode="json")}},
    )
    # This path swaps the creative WITHOUT rebuilding the plan, so the rebuild diff
    # never sees it — and a client replacing Jane's image with their own footage is
    # exactly the correction §1.5 exists to count.
    from .campaign_record import record_direct_modification

    await record_direct_modification(
        db, thread_id=doc.get("thread_id", ""), brand_id=brand_ctx.get("brand_id", ""),
        field="creative", before=previous_image, after=body.reference_image_url,
    )
    return {"plan_id": plan_id, "creative": plan.creative.model_dump(mode="json")}


class PlanAdBody(BaseModel):
    source: str = "generate"           # generate | upload
    # Working through "test N ideas": a no-op once the plan has what it asked for, so a
    # reload part-way can't overshoot, or undo an ad the client has since removed.
    auto: bool = False
    reference_image_url: str = ""
    is_video: bool = False
    asset_attestation: Optional[str] = None
    creative_path: str = ""            # "" | ai_video | ugc
    video_job_id: str = ""
    ugc_kind: str = ""
    ugc_rights_confirmed: bool = False


class PlanLayoutBody(BaseModel):
    layout: str


async def _pending_meta_plan(db, plan_id: str, brand_ctx: dict) -> tuple[dict, CampaignPlan]:
    doc = await db["jane_ads_pending_plans"].find_one({"plan_id": plan_id})
    if not doc or doc.get("brand_id") != brand_ctx.get("brand_id"):
        raise HTTPException(status_code=404, detail="Plan not found")
    if doc["status"] != "pending":
        raise HTTPException(status_code=409, detail=f"This plan is already {doc['status']}.")
    plan = CampaignPlan.model_validate(doc["plan"])
    if not plan.platforms or plan.platforms[0].platform != Platform.META or not plan.creative:
        raise HTTPException(status_code=400, detail="Testing several ads is only available on Instagram & Facebook.")
    return doc, plan


def _apply_budget_layout(plan: CampaignPlan) -> None:
    """Lay the plan's ads out the way the PRD's budget table says — unless the owner chose."""
    from . import concepts as concepts_mod
    p = plan.platforms[0]
    ads = 1 + len(plan.concepts)
    if not plan.ad_layout_chosen:
        plan.ad_layout, plan.ad_set_count = concepts_mod.layout_for_budget(p.budget_ngn, p.days, ads)
    elif plan.ad_layout == concepts_mod.ABO and not concepts_mod.can_split(p.budget_ngn, p.days, ads):
        plan.ad_layout, plan.ad_set_count = concepts_mod.SINGLE_AD_SET, 1


async def _save_plan_ads(db, plan_id: str, plan: CampaignPlan) -> dict:
    from . import concepts as concepts_mod
    _apply_budget_layout(plan)
    await db["jane_ads_pending_plans"].update_one(
        {"plan_id": plan_id}, {"$set": {"plan": plan.model_dump(mode="json")}})
    p = plan.platforms[0]
    ads = 1 + len(plan.concepts)
    return {"plan_id": plan_id, "concepts": [c.model_dump(mode="json") for c in plan.concepts],
            "ad_layout": plan.ad_layout, "ad_set_count": concepts_mod.ad_set_total(ads, plan.ad_layout, plan.ad_set_count),
            "concepts_wanted": plan.concepts_wanted,
            "can_split": concepts_mod.can_split(p.budget_ngn, p.days, ads),
            "recommended": concepts_mod.budget_structure(p.budget_ngn / max(1, p.days))}


@router.post("/meta/plan/{plan_id}/ads")
async def meta_plan_add_ad(
    plan_id: str,
    body: PlanAdBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
    request: Request = None,
) -> dict:
    """Add another ad to the test this plan runs: one Jane makes, or the client's own
    photo or video. Any mix works, and each answers to the same checks as the first."""
    from app.services.CreditService import credit_service
    from . import concepts as concepts_mod
    from .creative import creative_from_upload, generate_ad_creative, service_area_from_geo
    from .creative_paths import disclose, without_budget
    from .policy import Severity, review_ad_creative

    doc, plan = await _pending_meta_plan(db, plan_id, brand_ctx)
    if body.auto and 1 + len(plan.concepts) >= plan.concepts_wanted:
        plan.concepts_wanted = 0
        return await _save_plan_ads(db, plan_id, plan)
    if 1 + len(plan.concepts) >= concepts_mod.MAX_ADS:
        raise HTTPException(status_code=400, detail=f"A test can hold up to {concepts_mod.MAX_ADS} ads.")
    req = CampaignRequest.model_validate(doc["req"])
    user_id = brand_ctx.get("user_id") or ""
    brand_id = brand_ctx.get("brand_id")
    variant = doc.get("selected_plan_variant") or {}
    city = plan.geo.city if plan.geo else ""
    shared = dict(
        user_id=user_id, db=db, brand_id=brand_id, city=city,
        service_area=service_area_from_geo(plan.geo, city),
        audience_segment=variant.get("audience_segment", ""), who_its_for=variant.get("who_its_for", ""),
        destination_type=plan.destination_type, destination_cta=plan.destination_cta,
    )
    name = req.business_name or doc.get("business_name") or "Your Business"
    # The budget is how the ad runs, never a price to print on it.
    clean_brief = without_budget(req.description, (doc.get("understood") or {}).get("budget_ngn"))
    prov: dict = {}
    if body.source == "generate":
        if not await credit_service.check_sufficient_credits(user_id, required=1):
            raise HTTPException(status_code=402, detail="You're out of content credits. Top up, or add your own photo or video.")
        from . import ad_image_billing
        _wallet = await credit_service.get_user_wallet(user_id)
        # Billing on: a style this balance can't pay for is never picked for the extra ad.
        _unaffordable = ad_image_billing.styles_costing_more_than(_wallet.credits_remaining if _wallet else 0)
        angle = concepts_mod.next_angle([c.concept for c in [plan.creative, *plan.concepts]])
        from app.utils.image_usage import counting as _counting_images
        with _counting_images() as _added_image_calls:
            ad = await generate_ad_creative(
                name, req.category, req.goal.value, concepts_mod.brief_for(clean_brief, angle),
                behaviour=plan.behaviour.value, budget_ngn=req.budget_ngn,
                exclude_format_ids=[c.vsg01_format_id for c in [plan.creative, *plan.concepts] if c.vsg01_format_id]
                + _unaffordable,
                image_layout=concepts_mod.layout_for(angle),
                **shared)
        ad.concept = angle
    else:
        path_body = MetaLaunchFromMessageBody(
            message=doc.get("message") or "", creative_source="upload",
            reference_image_url=body.reference_image_url, is_video=body.is_video,
            creative_path=body.creative_path, video_job_id=body.video_job_id,
            ugc_kind=body.ugc_kind, ugc_rights_confirmed=body.ugc_rights_confirmed)
        prov = await _resolve_creative_path(path_body, brand_ctx, db)
        if not path_body.reference_image_url:
            raise HTTPException(status_code=400, detail="Upload the photo or video first.")
        ad = await creative_from_upload(
            name, req.category, path_body.reference_image_url, req.goal.value, clean_brief,
            is_video=path_body.is_video, asset_attestation=body.asset_attestation, **shared)
    if not ad.image_url:
        raise HTTPException(status_code=503, detail=_AI_DIFFICULTIES)
    if prov:
        ad.provenance = prov
        ad.primary_text = disclose(ad.primary_text, prov)
    blocking = [v for v in review_ad_creative(ad.headline, ad.primary_text, platform=Platform.META.value).violations
                if v.severity == Severity.BLOCK]
    if blocking:
        raise HTTPException(status_code=400, detail=f"Can't use this ad — {blocking[0].guidance}")
    if body.source == "generate":
        from . import ad_image_billing
        _charged = ad_image_billing.credits_to_charge(ad.vsg01_format_id)
        await credit_service.deduct_credit(user_id, campaign_id=doc["business_id"], reason="campaign_generation",
                                           amount=_charged)
        await ad_image_billing.record(
            db, user_id=user_id, brand_id=brand_ctx.get("brand_id"), campaign_id=doc["business_id"],
            format_id=ad.vsg01_format_id, image_calls=_added_image_calls.n, charged=_charged)
    plan.concepts.append(ad)
    if 1 + len(plan.concepts) >= plan.concepts_wanted:
        plan.concepts_wanted = 0
    saved = await _save_plan_ads(db, plan_id, plan)
    # Kept on the plan, but the client may never see it: don't charge for that.
    if body.source == "generate" and request is not None and await request.is_disconnected():
        await _refund_undelivered_ad(brand_ctx, doc["business_id"])
    return saved


class PlanAdEditBody(BaseModel):
    headline: str = ""
    primary_text: str = ""


@router.post("/meta/plan/{plan_id}/ad-jobs")
async def meta_plan_start_ad_job(
    plan_id: str,
    body: PlanAdBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Add an ad in the background: see ad_jobs.py for why."""
    from . import ad_jobs
    await _pending_meta_plan(db, plan_id, brand_ctx)
    job_id = await ad_jobs.start(db, brand_ctx.get("brand_id"),
                                 lambda: meta_plan_add_ad(plan_id, body, db, brand_ctx))
    return {"job_id": job_id}


@router.get("/ad-jobs/{job_id}")
async def read_ad_job(
    job_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    from . import ad_jobs
    return await ad_jobs.read(db, brand_ctx.get("brand_id"), job_id)


@router.patch("/meta/plan/{plan_id}/ads/{index}")
async def meta_plan_edit_ad(
    plan_id: str,
    index: int,
    body: PlanAdEditBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Edit the words of an added ad. Same checks as the main ad's caption edit."""
    from .creative_paths import disclose
    from .policy import Severity, review_ad_creative

    _, plan = await _pending_meta_plan(db, plan_id, brand_ctx)
    if not 0 <= index < len(plan.concepts):
        raise HTTPException(status_code=404, detail="That ad isn't in this plan.")
    headline, text = body.headline.strip(), body.primary_text.strip()
    if not headline or not text:
        raise HTTPException(status_code=400, detail="Headline and caption cannot be empty.")
    if len(headline) > 40:
        raise HTTPException(status_code=400, detail="Keep the headline to 40 characters.")
    blocking = [v for v in review_ad_creative(headline, text, platform=Platform.META.value).violations
                if v.severity == Severity.BLOCK]
    if blocking:
        raise HTTPException(status_code=400, detail=f"Ad copy rejected: {blocking[0].guidance}")
    ad = plan.concepts[index]
    ad.headline, ad.primary_text = headline, disclose(text, ad.provenance)
    return await _save_plan_ads(db, plan_id, plan)


@router.delete("/meta/plan/{plan_id}/ads/{index}")
async def meta_plan_remove_ad(
    plan_id: str,
    index: int,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Take an added ad back out of the test. `index` counts the added ads only, so the
    plan always keeps its main ad."""
    _, plan = await _pending_meta_plan(db, plan_id, brand_ctx)
    if not 0 <= index < len(plan.concepts):
        raise HTTPException(status_code=404, detail="That ad isn't in this plan.")
    plan.concepts.pop(index)
    plan.concepts_wanted = 0
    return await _save_plan_ads(db, plan_id, plan)


@router.post("/meta/plan/{plan_id}/layout")
async def meta_plan_set_layout(
    plan_id: str,
    body: PlanLayoutBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """All the ads in one ad set, one ad set each with an equal budget, or "auto": whatever the
    PRD budget table recommends for this budget (which may group the ads into a few ad sets)."""
    from . import concepts as concepts_mod
    if body.layout not in (concepts_mod.SINGLE_AD_SET, concepts_mod.ABO, "auto"):
        raise HTTPException(status_code=400, detail="Unknown layout.")
    _, plan = await _pending_meta_plan(db, plan_id, brand_ctx)
    p = plan.platforms[0]
    ads = 1 + len(plan.concepts)
    if body.layout == "auto":
        plan.ad_layout_chosen = False
        return await _save_plan_ads(db, plan_id, plan)
    if body.layout == concepts_mod.ABO and not concepts_mod.can_split(p.budget_ngn, p.days, ads):
        raise HTTPException(status_code=400, detail=f"Each ad set needs at least ₦{C.MIN_DAILY_SPEND_NGN:,.0f} a day. "
                                                    "Raise the budget or test fewer ads.")
    plan.ad_layout = body.layout
    plan.ad_set_count = ads if body.layout == concepts_mod.ABO else 1
    plan.ad_layout_chosen = True
    return await _save_plan_ads(db, plan_id, plan)


class PlanLaunchBody(BaseModel):
    # The client confirmed they deliver to places outside their saved service area.
    allow_out_of_area: bool = False


# A launch normally finishes in seconds-to-minutes. A claim this old means the request
# that held it never finished (the server restarted mid-launch) — nothing will ever
# release it, and the plan would refuse every launch forever ("already being launched").
_STALE_LAUNCH_AFTER = 20 * 60


async def _release_if_stale_launch(db, doc: dict) -> dict:
    """Give an abandoned "launching" plan back to "pending" so it can be launched again.
    Platforms create the campaign switched off and only switch it on as the last step,
    and the wallet is charged only after success — so an interrupted launch has spent
    nothing and left nothing running."""
    from datetime import datetime, timezone
    from . import launch_governance as gov
    if doc.get("status") != "launching":
        return doc
    started = doc.get("launching_at")
    if started is None:
        return doc
    if getattr(started, "tzinfo", None) is None:
        started = started.replace(tzinfo=timezone.utc)
    if (datetime.now(timezone.utc) - started).total_seconds() < _STALE_LAUNCH_AFTER:
        return doc
    print(f"[Launch] plan {doc.get('plan_id')} stuck launching since {started.isoformat()} — released", flush=True)
    await gov.release(db, doc["plan_id"], "system",
                      "The previous launch was interrupted before it finished — nothing was charged.")
    return await db["jane_ads_pending_plans"].find_one({"plan_id": doc["plan_id"]}) or doc


@router.get("/meta/plan/{plan_id}/status")
async def meta_plan_status(
    plan_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Where a plan's launch stands, for the page to follow along. A video launch can
    outlast the browser's connection (the TikTok video is re-encoded first), so the page
    can't rely on the launch request's own answer — it asks here instead of telling the
    person it failed, or "already launched", when it actually went through."""
    doc = await db["jane_ads_pending_plans"].find_one({"plan_id": plan_id})
    if not doc or doc.get("brand_id") != brand_ctx.get("brand_id"):
        raise HTTPException(status_code=404, detail="Plan not found")
    doc = await _release_if_stale_launch(db, doc)
    platforms = ((doc.get("plan") or {}).get("platforms") or [{}])
    return {
        "status": doc.get("status"),
        "campaign_id": doc.get("campaign_id") or "",
        "platform": (platforms[0] or {}).get("platform") or "",
        "last_launch_error": doc.get("last_launch_error") or "",
        "launch_note": doc.get("launch_note") or "",
    }


@router.post("/meta/plan/{plan_id}/launch")
async def meta_launch_plan(
    plan_id: str,
    body: Optional[PlanLaunchBody] = Body(None),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Plan-before-launch, step 2 — the ONLY place a plan actually becomes a real
    Meta campaign. Re-validates wallet + policy here at commit time (not when the
    plan was first built), since real time may have passed since planning."""
    from datetime import datetime, timezone
    from .policy import Severity, review_ad_creative

    from . import launch_governance as gov

    brand_id = brand_ctx.get("brand_id")
    actor = brand_ctx.get("user_id") or ""
    await gov.require_launch_role(db, brand_ctx)
    doc = await db["jane_ads_pending_plans"].find_one({"plan_id": plan_id})
    if not doc or doc.get("brand_id") != brand_id:
        raise HTTPException(status_code=404, detail="Plan not found")
    doc = await _release_if_stale_launch(db, doc)
    if doc["status"] == "launching":
        raise HTTPException(status_code=409, detail="This plan is already being launched — give it a moment, then refresh.")
    if doc["status"] != "pending":
        raise HTTPException(status_code=409, detail=f"This plan is already {doc['status']} — describe a new campaign to Jane to plan another.")
    expires_at = doc["expires_at"]
    if hasattr(expires_at, "tzinfo") and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) > expires_at:
        await db["jane_ads_pending_plans"].update_one({"plan_id": plan_id}, {"$set": {"status": "expired"}})
        raise HTTPException(status_code=410, detail="This plan has expired — describe the campaign to Jane again to make a fresh one.")

    plan = CampaignPlan.model_validate(doc["plan"])
    req = CampaignRequest.model_validate(doc["req"])

    # The brand's standing brief: service area, exclusions and format constraints
    # are held at launch, not just shown on the plan.
    from . import brief as ads_brief
    checks = ads_brief.check_plan(doc["plan"], doc["req"], await ads_brief.load(db, brand_id))
    blocks = ads_brief.unresolved_blocks(checks, bool(body and body.allow_out_of_area))
    if blocks:
        raise HTTPException(status_code=400, detail=blocks[0]["message"])

    # Re-resolve the ads connection AND the destination at commit time rather than
    # trusting the page_id/number/link frozen into the plan when it was first built —
    # real time has passed, and this is exactly the moment a client who just fixed a
    # rejected WhatsApp number (Meta: "not linked to your account"), a typo'd website
    # or the wrong Instagram handle needs the retry to actually pick up their
    # correction, not silently resend the stale one.
    from .ads_connection import AdsConnectionRequired, resolve_ads_page_for_launch
    from .destination import DestinationType, build_link, coerce_type, get_brand_destination

    brand_destination = await get_brand_destination(db, brand_id)
    destination_type = coerce_type(brand_destination["destination_type"])
    # Only a WhatsApp destination needs the linked number; a website/Instagram-DM
    # brand may have none at all, and must not be blocked on one.
    require_whatsapp = (
        plan.goal != Goal.FOLLOWERS and destination_type == DestinationType.WHATSAPP
    )
    if plan.platforms and plan.platforms[0].platform in (Platform.GOOGLE, Platform.TIKTOK):
        # Google runs in the brand's own Google Ads account, TikTok under URI's own
        # advertiser and identity — neither has a Meta Page, so a lapsed Facebook
        # connection must not block them (plan time already skips it for TikTok).
        # Google's own gate (linked account, re-checked with Google) runs in _do_launch.
        from .whatsapp import get_brand_whatsapp
        ads_conn = {"page_id": "", "whatsapp_number": await get_brand_whatsapp(db, brand_id) or ""}
    else:
        try:
            ads_conn = await resolve_ads_page_for_launch(
                db, brand_ctx.get("user_id"), brand_id, require_whatsapp=require_whatsapp,
            )
        except AdsConnectionRequired as e:
            raise HTTPException(status_code=409, detail=f"meta_connection_{e.state.value}")
    plan.page_id = ads_conn["page_id"]

    # A WhatsApp campaign requires a WhatsApp NUMBER — enforced above by
    # resolve_ads_page_for_launch(require_whatsapp=True), which refuses a brand that
    # has none configured.
    #
    # It deliberately does NOT also require Meta to confirm the number is linked to
    # the Page. That was gated on GET /{page}?fields=whatsapp_number,
    # has_whatsapp_number, which is not a usable oracle: on Page 203213912878798 both
    # fields come back absent while Meta validates a native Click-to-WhatsApp ad set
    # on that very Page (live-verified 2026-09-09), so the gate 409'd launches that
    # would have succeeded. Whether native is possible is now settled by the adapter
    # dry-running the real ad set against Meta, which falls back to a wa.me link ad
    # only on the one error that actually means "not linked" (subcode 1487246).

    plan.whatsapp_number = ads_conn["whatsapp_number"]
    plan.destination_type = destination_type.value
    plan.destination_link = build_link(
        destination_type,
        whatsapp_number=ads_conn["whatsapp_number"] or brand_destination["whatsapp_number"],
        website_url=brand_destination["website_url"],
        instagram_username=brand_destination["instagram_username"],
        custom_url=brand_destination["custom_url"],
    )
    plan.destination_cta = brand_destination["destination_cta"]
    if plan.creative is not None:
        from .creative_paths import disclose
        for ad in [plan.creative, *plan.concepts]:
            ad.primary_text = disclose(ad.primary_text, ad.provenance)
    if plan.goal != Goal.FOLLOWERS and not plan.destination_link:
        raise HTTPException(
            status_code=400,
            detail="This ad has nowhere to send people — set your ad destination (WhatsApp number, website, or Instagram handle) and try again.",
        )

    # The objective's own configuration, re-checked at commit for the same reason as
    # the destination above: the brand's destination is re-resolved here, so a client
    # who switched their brand destination to a website after choosing a Traffic
    # campaign — or to WhatsApp under an objective that cannot use it — only becomes
    # invalid at this moment, and launching anyway spends their money on a campaign
    # optimising for something it cannot deliver.
    from .objectives import validate as validate_objective

    objective_problems = validate_objective(
        plan.objective,
        destination_type=plan.destination_type,
        desired_action=plan.desired_action,
        destination_link=plan.destination_link,
        require_action=False,
    )
    if objective_problems:
        raise HTTPException(status_code=400, detail=objective_problems[0])

    # Policy re-check at commit — cheap and deterministic, and real time has passed
    # since the plan was built, so this is a genuine safety re-validation, not just
    # a formality.
    launch_platform_value = plan.platforms[0].platform.value if plan.platforms else Platform.META.value
    for ad in [plan.creative, *plan.concepts]:
        policy_result = review_ad_creative(ad.headline, ad.primary_text, platform=launch_platform_value)
        blocking = [v for v in policy_result.violations if v.severity == Severity.BLOCK]
        if blocking:
            raise HTTPException(status_code=400, detail=f"Can't launch this ad — {blocking[0].guidance}")

    # TEMP (2026-09-17, revert when real TikTok testing is done): carried over from
    # /meta/plan-from-message via the pending-plan doc.
    fee_bypassed = bool(doc.get("fee_bypassed", False))
    from . import google_flow
    own_billing = False
    if plan.platforms and plan.platforms[0].platform == Platform.GOOGLE:
        # Where it runs is the brand's choice at THIS moment — they may have switched
        # between planning and launching — so the wallet is gated and charged on that.
        own_billing = (await google_flow.get_mode(db, brand_ctx.get("brand_id"))) == "own"
        plan.google_keyword_context = {**(plan.google_keyword_context or {}),
                                       "billing": "own" if own_billing else "uri"}
    balance, sufficient = await _wallet_status(db, doc["business_id"], req.budget_ngn, fee_bypassed, own_billing)
    if not sufficient:
        raise HTTPException(status_code=400,
                             detail=_wallet_shortfall_message(balance, req.budget_ngn, fee_bypassed, own_billing))

    built = _PlanBuildResult(
        business_id=doc["business_id"], req=req, plan=plan,
        jane_platforms=doc["jane_platforms"], forced_to_meta=doc["forced_to_meta"],
        geo_dump=doc.get("geo_dump"), understood=doc["understood"],
        budget_estimate=doc.get("budget_estimate"), summary=doc.get("summary"),
        thread_id=doc.get("thread_id", ""), fee_bypassed=fee_bypassed,
    )
    # Claimed atomically before Meta is called: a double-click or a retried request
    # finds the plan already launching instead of creating a second campaign.
    if not await gov.claim(db, plan_id, actor):
        raise HTTPException(status_code=409, detail="This plan is already being launched — give it a moment, then refresh.")
    config = await gov.record_approval(db, doc, actor, _total_due_ngn(req.budget_ngn, fee_bypassed, own_billing))
    await gov.audit(db, brand_id, "", "campaign_submitted", actor, plan_id=plan_id, config_hash=config)
    try:
        result = await _do_launch(built, doc["message"], doc["business_name"], brand_ctx, db)
    except Exception as e:
        # Meta has no campaign (_do_launch rolls a partial one back before raising),
        # so the plan goes back to pending to be fixed and launched again.
        why = e.detail if isinstance(e, HTTPException) else str(e)
        await gov.release(db, plan_id, actor, str(why))
        await gov.audit(db, brand_id, "", "campaign_launch_failed", actor, plan_id=plan_id, error=str(why)[:300])
        raise

    # Take the money now the campaign really exists on Meta. Charged AFTER the launch,
    # never before: a launch that fails raises out of _do_launch above, and a client
    # must not be debited for a campaign that was never created.
    #
    # The budget is committed at this point — the full stated budget leaves the wallet
    # and is not refunded if Meta under-delivers, which is why billing.py must not
    # charge this campaign again as it spends (it skips any record carrying
    # charged_upfront_ngn; without that the client would pay twice for the same ads).
    campaign_id = result["launch"]["campaign_id"]
    due = _total_due_ngn(req.budget_ngn, fee_bypassed, own_billing)
    try:
        from .store import MongoWalletStore
        from .wallet import InsufficientFundsError, WalletService

        await WalletService(MongoWalletStore(db)).charge_ad_spend(
            doc["business_id"], due, campaign_id=campaign_id,
        )
        # Bug (pre-existing, surfaced by TikTok campaigns first existing at all):
        # this always wrote to jane_ads_meta_campaigns regardless of which collection
        # the campaign actually lives in. Harmless while every launch was Meta, but
        # for a TikTok campaign it silently stamped a DIFFERENT (non-matching) row,
        # leaving the real jane_ads_tiktok_campaigns record without
        # charged_upfront_ngn — so stated_budget_from_record() fell through to the
        # ad_spend × LEGACY_AD_SPEND_MARKUP reconstruction and showed the wrong
        # BUDGET on the campaign card (e.g. ₦35,000 charged displayed as ₦38,500).
        charged_collection = {"tiktok": "jane_ads_tiktok_campaigns",
                              "google": "jane_ads_google_campaigns"}.get(
                                  result["launch"].get("platform"), "jane_ads_meta_campaigns")
        await db[charged_collection].update_one(
            {"campaign_id": campaign_id},
            {"$set": {"charged_upfront_ngn": due,
                      # own account: the wallet paid the fee; Google bills them the spend
                      **({"google_billing": "own"} if own_billing else {})}},
        )
        # The decision record (CI-SPEC-01 Part 1). Written here because this is the
        # moment every input still exists together — the understanding, the ranked
        # plans, the corpus citations and what was actually charged. Best-effort: it
        # never raises, so it cannot cost a launch the client has just paid for.
        if plan.concepts:
            # Each concept registered with what it tests, so Growth can judge them apart.
            # Best-effort: the campaign is live and paid for either way.
            from .growth import creative as growth_creative
            try:
                launched = await db["jane_ads_meta_campaigns"].find_one({"campaign_id": campaign_id}) or {}
                for ad, ad_id in zip([plan.creative, *plan.concepts], launched.get("ad_ids") or []):
                    await growth_creative.register(
                        db, brand_ctx.get("brand_id", ""), campaign_id, ad_id,
                        {"concept": ad.concept, "hook": ad.headline, "image": ad.image_url},
                        "concepts", brand_ctx.get("user_id") or "")
            except Exception as e:
                print(f"[launch] concept registration skipped for {campaign_id}: {e}", flush=True)
        from .campaign_record import write_campaign_record

        await write_campaign_record(
            db, campaign_id=campaign_id,
            brand_id=brand_ctx.get("brand_id", ""),
            business_id=doc["business_id"],
            plan_doc=doc,
            stated_budget_ngn=due,
            ad_spend_ngn=req.budget_ngn,
            service_fee_ngn=round(due - req.budget_ngn, 2),
        )
        result["wallet"] = {
            "charged_ngn": due,
            "balance_ngn": await WalletService(MongoWalletStore(db)).get_balance(doc["business_id"]),
        }
    except InsufficientFundsError as e:
        # The gate above passed, so this is a race (a concurrent launch or charge) or
        # a wallet suspended in between. The campaign IS live on Meta and paused, so
        # the honest thing is to say so rather than pretend the launch failed.
        print(f"[launch] campaign {campaign_id} created but wallet charge failed: {e}", flush=True)
        result["wallet"] = {"charged_ngn": 0.0, "charge_failed": True}
    except Exception as e:
        # The campaign exists on Meta, so the plan must never return to pending — a
        # retry would create a second one. Surface the bookkeeping failure instead.
        print(f"[launch] campaign {campaign_id} created but post-launch bookkeeping failed: {e}", flush=True)
        result["wallet"] = {"charged_ngn": 0.0, "charge_failed": True}

    await gov.mark_launched(db, plan_id, actor, campaign_id, config_hash=config,
                            launch_note=((result.get("launch") or {}).get("note") or ""))
    await gov.audit(db, brand_id, campaign_id, "campaign_published", actor, plan_id=plan_id,
                    status="paused", config_hash=config)
    return result


@router.get("/brief")
async def get_ads_brief(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """The brand's standing ads brief — saved once, applied to every plan."""
    from . import brief as ads_brief
    return {"brief": await ads_brief.load(db, brand_ctx.get("brand_id")),
            "constraint_options": ads_brief.CONSTRAINTS, "tracking_options": list(ads_brief.TRACKING)}


@router.put("/brief")
async def put_ads_brief(
    payload: dict = Body(...),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    from . import brief as ads_brief
    from . import launch_governance as gov
    saved = await ads_brief.save(db, brand_ctx.get("brand_id"), payload, brand_ctx.get("user_id") or "")
    await gov.audit(db, brand_ctx.get("brand_id"), "", "brief_completed", brand_ctx.get("user_id") or "",
                    fields=sorted(ads_brief.normalise(payload)))
    return {"brief": saved}


@router.get("/mode")
async def get_ads_mode(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Guided or Advanced — how much of the ads machinery this user sees for this brand."""
    from . import brief as ads_brief
    return {"mode": await ads_brief.load_mode(db, brand_ctx.get("brand_id") or "", brand_ctx.get("user_id") or ""),
            "modes": list(ads_brief.MODES)}


@router.put("/mode")
async def put_ads_mode(
    payload: dict = Body(...),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    from . import brief as ads_brief
    from . import launch_governance as gov
    try:
        mode = await ads_brief.save_mode(db, brand_ctx.get("brand_id") or "", brand_ctx.get("user_id") or "",
                                         str(payload.get("mode") or ""))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await gov.audit(db, brand_ctx.get("brand_id"), "", "mode_changed", brand_ctx.get("user_id") or "", mode=mode)
    return {"mode": mode}


@router.get("/creative/paths")
async def creative_paths_for_brand(
    category: str = "",
    description: str = "",
    has_own_media: bool = False,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Which creative paths the brand's brief leaves open, and which Jane suggests first."""
    from . import brief as ads_brief
    from . import creative_paths as cp
    brief = await ads_brief.load(db, brand_ctx.get("brand_id") or "")
    return {**cp.recommend(category, description, brief, has_own_media),
            "ugc_kinds": {k: v["label"] for k, v in cp.UGC_KINDS.items()}}


@router.get("/creative/ai-videos")
async def creative_ai_videos(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """The user's finished AI studio videos that can become an ad."""
    from . import creative_paths as cp
    return {"videos": await cp.ai_videos(db, brand_ctx.get("user_id") or "")}


@router.post("/creative/creator-brief")
async def creative_creator_brief(
    payload: dict = Body(...),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """CR-06: a filmable brief for a creator, customer or the owner's team."""
    from . import brief as ads_brief
    from . import creative_paths as cp
    from .creative import get_brand_context, write_shoot_script
    from .nl import parse_message

    brief = await ads_brief.load(db, brand_ctx.get("brand_id") or "")
    if not cp.availability(brief)["ugc"]["open"]:
        raise HTTPException(status_code=400, detail="Your ads brief rules out creator or UGC-style content.")
    kind = str(payload.get("ugc_kind") or "creator_style")
    if kind not in cp.UGC_KINDS:
        raise HTTPException(status_code=400, detail="Unknown kind of video.")
    user_id = brand_ctx.get("user_id") or ""
    brand_context = await get_brand_context(user_id, db, brand_ctx.get("brand_id")) if user_id else {}
    name = str(payload.get("business_name") or brand_context.get("brand_name") or "")
    category = str(payload.get("category") or brand_context.get("industry") or "")
    description = str(payload.get("description") or "")
    shots = None
    try:
        parsed = await parse_message(description, name, category)
        description = cp.without_budget(description, parsed.budget_ngn)
        script = await write_shoot_script(name, category, "messages",
                                          "a real person on camera builds trust", description,
                                          brand_context, filmed_by=cp.FILMED_BY[kind])
        shots = [{"shot": f"Shot {i + 1} · {s.seconds}s", "direction": s.direction}
                 for i, s in enumerate(script.shots)] or None
    except Exception as e:
        print(f"[creator-brief] shoot script skipped: {e}", flush=True)
    return {"brief": cp.creator_brief(name, category, description, str(payload.get("offer") or ""), kind, shots)}


@router.get("/meta/plan/{plan_id}/checks")
async def plan_checks(
    plan_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """What this plan launches as, what it costs, and anything in it that conflicts with
    the brand's brief — before the client approves it."""
    from . import brief as ads_brief
    from . import launch_governance as gov
    doc = await db["jane_ads_pending_plans"].find_one({"plan_id": plan_id})
    if not doc or doc.get("brand_id") != brand_ctx.get("brand_id"):
        raise HTTPException(status_code=404, detail="Plan not found")
    req = CampaignRequest.model_validate(doc["req"])
    own = _google_own_billing(CampaignPlan.model_validate(doc["plan"]))
    due = _total_due_ngn(req.budget_ngn, bool(doc.get("fee_bypassed")), own)
    # Audience plans picked together each launch as their own campaign with the full budget.
    siblings = 1
    if doc.get("variant_group_id"):
        siblings = await db["jane_ads_pending_plans"].count_documents(
            {"brand_id": doc.get("brand_id"), "variant_group_id": doc["variant_group_id"],
             "status": {"$in": ["pending", "launching", "launched"]}})
    checks = ads_brief.check_plan(doc["plan"], doc["req"], await ads_brief.load(db, brand_ctx.get("brand_id")),
                                  max(1, siblings))
    return {**checks, "costs": ads_brief.costs(doc["req"], due),
            "can_launch": await gov.can_launch(db, brand_ctx)}


# ── Review step — the plan as fields the client can edit before it launches ───

class PlanFieldsBody(BaseModel):
    edits: dict = Field(default_factory=dict)   # {field_key: new value}


async def _load_pending_plan(db, plan_id: str, brand_id: str) -> dict:
    doc = await db["jane_ads_pending_plans"].find_one({"plan_id": plan_id})
    if not doc or doc.get("brand_id") != brand_id:
        raise HTTPException(status_code=404, detail="Plan not found")
    doc = await _release_if_stale_launch(db, doc)
    if doc.get("status") != "pending":
        raise HTTPException(
            status_code=409,
            detail=f"This plan is already {doc['status']} — describe a new campaign to Jane to plan another.",
        )
    return doc


def _preferred_platform_for_challenge(plan: CampaignPlan) -> str:
    """What to pin the rebuild to when a Plan Defence "challenge" corrects a plan.

    Live-caught 2026-09-23: the challenge rebuild used to construct its synthetic
    MetaLaunchFromMessageBody with no preferred_platform at all, so a TikTok plan
    (chosen via an explicit override, not Jane's own silent pick) went back
    through Jane's own platform decision on any follow-up correction — a client
    correcting their budget on a TikTok plan could get a Meta plan back, with
    their platform choice quietly overturned by an unrelated question. Re-reads
    the platform straight off the plan being corrected, matching what the
    original launch request pinned."""
    if plan.platforms and plan.platforms[0].platform == Platform.TIKTOK:
        return "tiktok"
    if plan.platforms and plan.platforms[0].platform == Platform.GOOGLE:
        return "google"
    return ""


@router.get("/meta/plan/{plan_id}/fields")
async def meta_plan_fields(
    plan_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """The plan as editable lines — what the review step renders.

    Sits between "here is the plan" and "launch it", so the client changes the ad
    before their money moves rather than discovering it afterwards in Ads Manager.
    """
    from .plan_fields import describe

    doc = await _load_pending_plan(db, plan_id, brand_ctx.get("brand_id"))
    plan = CampaignPlan.model_validate(doc["plan"])
    req = CampaignRequest.model_validate(doc["req"])
    return {"plan_id": plan_id, "fields": describe(plan, req)}


@router.patch("/meta/plan/{plan_id}/fields")
async def meta_plan_edit_fields(
    plan_id: str,
    body: PlanFieldsBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Save the client's edits onto the pending plan.

    Every edit is validated against the same machinery the launch uses — Meta's own
    location and interest catalogues, the policy scan, the brand's spend cap — so an
    edit accepted here cannot fail at launch. Rejections come back per field and do
    not discard the edits that were fine.

    The launch endpoint reloads this document, so what is saved here is exactly what
    becomes the ad.
    """
    from datetime import datetime, timezone

    from app.core.config import settings

    from .plan_fields import apply_edits, describe, rebuild_summary

    brand_id = brand_ctx.get("brand_id")
    doc = await _load_pending_plan(db, plan_id, brand_id)
    if not body.edits:
        raise HTTPException(status_code=400, detail="No edits supplied.")

    plan = CampaignPlan.model_validate(doc["plan"])
    req = CampaignRequest.model_validate(doc["req"])
    # TikTok credentials threaded through separately (keyword-only) — locations
    # now resolve against TikTok's own /tool/region/ for a TikTok plan rather
    # than Meta's Graph API, which the positional access_token below is for.
    new_plan, new_req, applied, rejections = await apply_edits(
        plan, req, body.edits, settings.META_ADS_ACCESS_TOKEN,
        tiktok_advertiser_id=settings.TIKTOK_ADS_ADVERTISER_ID,
        tiktok_access_token=settings.TIKTOK_ADS_ACCESS_TOKEN,
    )

    rebuilt_summary = None
    if applied:
        # Rebuild Jane's reasoning from the edited plan before persisting, so what is
        # stored and what is shown describe the same campaign. Her prose names the
        # budget, duration, pockets and interests, so patching the numbers alone left
        # the card arguing for choices the client had already overruled.
        rebuilt_summary = await rebuild_summary(
            db, new_plan, new_req, doc.get("audience_text", ""))
        await db["jane_ads_pending_plans"].update_one(
            {"plan_id": plan_id},
            {"$set": {
                "plan": new_plan.model_dump(mode="json"),
                "req": new_req.model_dump(mode="json"),
                **({"summary": rebuilt_summary} if rebuilt_summary else {}),
                "edited_by_client": True,
                "client_edits": [*(doc.get("client_edits") or []), {
                    "fields": applied,
                    "at": datetime.now(timezone.utc),
                    "by": brand_ctx.get("user_id") or "",
                }],
            }},
        )
        from . import launch_governance as gov
        await gov.audit(db, brand_id, "", "strategy_edited", brand_ctx.get("user_id") or "",
                        plan_id=plan_id, fields=applied)
        # The record of what Jane decided must also carry what the CLIENT decided —
        # otherwise the intelligence layer learns from a plan nobody actually ran.
        try:
            from .campaign_record import record_plan_revision
            await record_plan_revision(
                db, thread_id=doc.get("thread_id", ""), brand_id=brand_id,
                previous={"plan": doc["plan"], "req": doc["req"]},
                current={"plan": new_plan.model_dump(mode="json"),
                         "req": new_req.model_dump(mode="json")},
                regeneration_reason=f"client edited: {', '.join(applied)}",
            )
        except Exception as e:
            print(f"[PlanFields] revision not recorded: {e}", flush=True)

    return {
        "plan_id": plan_id,
        "applied": applied,
        "rejected": rejections,
        "fields": describe(new_plan, new_req),
        # Jane's own plan card sits ABOVE this panel and renders from the payload the
        # planning call returned. Without these it keeps showing her original budget,
        # duration and pockets after the client has changed them — two contradictory
        # answers to "what is about to launch", which is exactly the confusion this
        # whole step exists to remove. Live-reported.
        "plan_edited": bool(applied),
        # Rebuilt from the edited plan — reach, cost per result and every sentence of
        # Jane's reasoning re-derived, not patched. None when it could not be rebuilt,
        # and the caller keeps the one it had.
        "summary": rebuilt_summary,
        "plan": {
            "platforms": [pl.model_dump(mode="json") for pl in new_plan.platforms],
            "geo": new_plan.geo.model_dump(mode="json") if new_plan.geo else None,
        },
        "creative": new_plan.creative.model_dump(mode="json") if new_plan.creative else None,
    }


# ── Plan Defence — Jane can explain/defend a plan she already built ───────────

class PlanAskBody(BaseModel):
    question: str
    confirm_correction: bool = False   # user already saw a challenge's re-derived
                                       # preview and wants it to REPLACE the stored
                                       # plan — never applied silently on first ask


@router.post("/meta/plan/{plan_id}/ask")
async def meta_plan_ask(
    plan_id: str,
    body: PlanAskBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Answer a question about an existing plan, run a what-if, or fold in a
    corrected foundation fact — the three follow-up shapes a real client asks after
    seeing a plan (Plan Defence spec). Never fabricates a number: questions/what-ifs
    only ever reference the plan's own persisted derivation or re-run the real
    decision engine; a challenge always shows its re-derived plan for confirmation
    before it replaces anything stored."""
    from datetime import datetime, timezone

    from .plan_defence import NlUnavailableError, classify_followup, explain_plan, what_if
    from .summary import CampaignSummary

    brand_id = brand_ctx.get("brand_id")
    doc = await db["jane_ads_pending_plans"].find_one({"plan_id": plan_id})
    if not doc or doc.get("brand_id") != brand_id:
        raise HTTPException(status_code=404, detail="Plan not found")
    if not (body.question or "").strip():
        raise HTTPException(status_code=400, detail="question is required")

    plan = CampaignPlan.model_validate(doc["plan"])
    req = CampaignRequest.model_validate(doc["req"])
    summary = CampaignSummary.model_validate(doc["summary"]) if doc.get("summary") else None

    intent = await classify_followup(body.question, current_budget_ngn=req.budget_ngn)
    now = datetime.now(timezone.utc)

    async def _log(kind: str, answer: str) -> None:
        await db["jane_ads_pending_plans"].update_one(
            {"plan_id": plan_id},
            {"$push": {"qa_log": {"question": body.question, "kind": kind, "answer": answer, "at": now}}},
        )

    if intent.kind == "question":
        if intent.what_if_budget_ngn:
            try:
                result = what_if(plan, req, intent.what_if_budget_ngn, summary)
            except ValueError as e:
                await _log("question", str(e))
                return {"kind": "question", "answer": str(e)}
            await _log("question", result.narrative)
            return {
                "kind": "question",
                "answer": result.narrative,
                "what_if": {
                    "changed": result.changed,
                    "original": result.original.model_dump(mode="json"),
                    "hypothetical": result.hypothetical.model_dump(mode="json"),
                },
            }
        try:
            answer = await explain_plan(body.question, plan, req, summary, doc.get("understood"))
        except NlUnavailableError:
            raise HTTPException(status_code=503, detail=_AI_DIFFICULTIES)
        await _log("question", answer)
        return {"kind": "question", "answer": answer}

    if intent.kind == "challenge":
        if doc["status"] != "pending":
            answer = (f"This campaign has already {doc['status']} — I can't fold a correction "
                     "into it here. Describe a new campaign to Jane to plan an updated one.")
            await _log("challenge", answer)
            return {"kind": "challenge", "answer": answer}

        # Reuse the whole existing re-plan machinery (Plan Defence spec §4) — fold the
        # correction into the flattened brief the SAME way consult() already reads it,
        # and reuse the existing creative image (no new content credit, no image churn)
        # since a foundation-fact correction is about targeting/budget, not the visual.
        # preferred_platform keeps a TikTok plan pinned — see
        # _preferred_platform_for_challenge's docstring for the live bug this fixes.
        synthetic_body = MetaLaunchFromMessageBody(
            message=f"{doc['message']} {body.question}".strip(),
            business_name=doc.get("business_name", ""),
            category=req.category,
            reuse_image_url=plan.creative.image_url if plan.creative else "",
            thread_id=doc.get("thread_id", ""),
            preferred_platform=_preferred_platform_for_challenge(plan),
            google_placement=(plan.google_keyword_context or {}).get("placement", ""),
        )
        rebuilt = await _build_campaign_plan(synthetic_body, brand_ctx, db)
        if isinstance(rebuilt, dict):
            return {"kind": "challenge", **rebuilt["early_return"]}

        preview = {
            "kind": "challenge",
            "stage": "challenge_preview" if not body.confirm_correction else "planned",
            "plan_id": plan_id,
            **_plan_response_dict(rebuilt),
        }
        if not body.confirm_correction:
            preview["note"] = "This reflects your correction — resend with confirm_correction=true to replace the current plan."
            await _log("challenge", rebuilt.plan.explanation)
            return preview

        await db["jane_ads_pending_plans"].update_one(
            {"plan_id": plan_id},
            {"$set": {
                "req": rebuilt.req.model_dump(mode="json"),
                "plan": rebuilt.plan.model_dump(mode="json"),
                "jane_platforms": rebuilt.jane_platforms,
                "forced_to_meta": rebuilt.forced_to_meta,
                "geo_dump": rebuilt.geo_dump,
                "understood": rebuilt.understood,
                "budget_estimate": rebuilt.budget_estimate,
                "summary": rebuilt.summary,
                "message": synthetic_body.message,
            }},
        )
        await _log("challenge", rebuilt.plan.explanation)
        return preview

    if intent.kind == "edit_ad":
        return await _ask_edit_ad(plan_id, doc, plan, req, intent, body.question, db, brand_ctx, _log)

    # "new_campaign" — never silently act on it as a correction to THIS plan.
    answer = ("That sounds like a new campaign rather than something about this one — "
             "describe it to Jane fresh and I'll plan it separately.")
    await _log("new_campaign", answer)
    return {"kind": "new_campaign", "answer": answer}


async def _ask_edit_ad(plan_id: str, doc: dict, plan: CampaignPlan, req: CampaignRequest, intent,
                       question: str, db, brand_ctx: dict, log) -> dict:
    """"Make ad 2's headline shorter", typed into Ask. Live-caught: Ask only answered
    questions, and a plain "change the second ad headline to …" was told it "sounds like
    a new campaign". The change goes through the SAME endpoints the Edit words button
    uses, so it answers to the same checks (headline length, ad policy) and is saved
    exactly as a hand edit would be."""
    from .plan_defence import NlUnavailableError, rewrite_ad_words

    async def _say(answer: str, **extra) -> dict:
        await log("edit_ad", answer)
        return {"kind": "edit_ad", "answer": answer, **extra}

    if doc.get("status") != "pending":
        return await _say("This campaign has already gone out, so its ads can't be changed here.")
    if plan.creative is None:
        return await _say("This plan has no ad to change yet.")
    total = 1 + len(plan.concepts)
    n = intent.ad_number or (1 if total == 1 else None)
    if n is None:
        return await _say(f"Which ad should I change — {', '.join(str(i) for i in range(1, total))} or {total}? "
                          "Say it like “make ad 2's headline shorter”.")
    if n > total:
        return await _say(f"This plan has {total} ad{'s' if total != 1 else ''} — which one did you mean?")

    current = plan.creative if n == 1 else plan.concepts[n - 2]
    cur_headline, cur_text = current.headline or "", current.primary_text or ""
    if intent.new_text and intent.ad_field in ("headline", "caption"):
        headline = intent.new_text if intent.ad_field == "headline" else cur_headline
        text = intent.new_text if intent.ad_field == "caption" else cur_text
    else:
        try:
            headline, text = await rewrite_ad_words(
                cur_headline, cur_text, intent.instruction or question, intent.ad_field,
                business=req.business_name)
        except NlUnavailableError:
            raise HTTPException(status_code=503, detail=_AI_DIFFICULTIES)

    try:
        if n == 1:
            res = await meta_plan_edit_fields(
                plan_id, PlanFieldsBody(edits={"headline": headline, "caption": text}), db, brand_ctx)
            if res.get("rejected"):
                reasons = res["rejected"]
                reason = (next(iter(reasons.values())) if isinstance(reasons, dict)
                          else (reasons[0].get("reason") if reasons and isinstance(reasons[0], dict) else str(reasons[0])))
                return await _say(f"I couldn't make that change: {reason}")
            updated = {"creative": res.get("creative"), "fields": res.get("fields")}
        else:
            res = await meta_plan_edit_ad(
                plan_id, n - 2, PlanAdEditBody(headline=headline, primary_text=text), db, brand_ctx)
            updated = {"concepts": res.get("concepts")}
    except HTTPException as e:
        return await _say(f"I couldn't make that change: {e.detail}")

    changed = []
    if headline != cur_headline:
        changed.append(f"headline now reads “{headline}”")
    if text != cur_text:
        changed.append("caption is rewritten" if headline != cur_headline else f"caption now reads “{text}”")
    what = " and its ".join(changed) if changed else "words are unchanged — that's already how it reads"
    return await _say(f"Done — ad {n}'s {what}.", ad_number=n, **updated)


@router.get("/budget-suggestions")
async def budget_suggestions(platform: str = "meta", days: int = 7,
                             brand_ctx: dict = Depends(get_active_brand_context)) -> dict:
    """Suggested budgets for the campaign builder, each saying what it buys."""
    from .budget_suggestions import suggest
    return suggest(platform, days)


@router.get("/budget-structure")
async def budget_structure(budget_ngn: float = 0.0, days: int = 7,
                           brand_ctx: dict = Depends(get_active_brand_context)) -> dict:
    """How many ads, in how many ad sets, this Meta budget should test (PRD WS5 budget table)."""
    from .concepts import budget_structure as structure_for
    days = max(1, int(days or 1))
    return {"days": days, **structure_for(float(budget_ngn or 0) / days)}


@router.get("/meta/campaigns")
async def meta_campaigns(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
    with_metrics: bool = True,
) -> dict:
    """List the active brand's campaigns for the management view — Meta and TikTok
    together (the route stays named /meta/campaigns for backwards compatibility;
    the frontend already calls it and matches the PRD's own "Jane decides the
    platform silently" philosophy — the caller never had to pick one). Each row
    carries its display fields (name, creative, budget) plus — when with_metrics —
    live reach/conversation/spend numbers pulled from the platform. Metrics
    failures per campaign are swallowed so one bad campaign never blanks the whole
    list."""
    from app.core.config import settings
    from .adapters.meta import MetaAdPlatformAdapter
    from .adapters.tiktok import TikTokAdsAdapter

    brand_id = brand_ctx.get("brand_id")
    if not brand_id:
        return {"campaigns": []}

    meta_records = await (db["jane_ads_meta_campaigns"]
                     .find({"brand_id": brand_id}, {"_id": 0})
                     .sort("created_at", -1).to_list(length=200))
    tiktok_records = await (db["jane_ads_tiktok_campaigns"]
                     .find({"brand_id": brand_id}, {"_id": 0})
                     .sort("created_at", -1).to_list(length=200))

    meta_adapter = None
    if with_metrics and settings.META_ADS_ACCESS_TOKEN and settings.META_AD_ACCOUNT_ID:
        meta_adapter = MetaAdPlatformAdapter(db, access_token=settings.META_ADS_ACCESS_TOKEN)
    tiktok_adapter = None
    if with_metrics and settings.TIKTOK_ADS_ACCESS_TOKEN and settings.TIKTOK_ADS_ADVERTISER_ID:
        tiktok_adapter = TikTokAdsAdapter(db, advertiser_id=settings.TIKTOK_ADS_ADVERTISER_ID, access_token=settings.TIKTOK_ADS_ACCESS_TOKEN)

    from . import google_flow
    google_records = await (db[google_flow.GOOGLE_CAMPAIGNS]
                     .find({"brand_id": brand_id}, {"_id": 0})
                     .sort("created_at", -1).to_list(length=200))
    # One dispatcher for all of them: each Google campaign lives in its brand's own account.
    google_adapter = (google_flow.GoogleCampaigns(db)
                      if with_metrics and google_records and google_flow.configured() else None)

    google_own = (await google_flow.get_mode(db, brand_id)) == "own"

    async def _row(platform_name, r):
        is_tiktok = platform_name == "tiktok"
        is_google = platform_name == "google"
        collection = (google_flow.GOOGLE_CAMPAIGNS if is_google
                      else "jane_ads_tiktok_campaigns" if is_tiktok else "jane_ads_meta_campaigns")
        adapter = google_adapter if is_google else tiktok_adapter if is_tiktok else meta_adapter
        if is_google and r.get("detached_at"):
            adapter = None      # URI let go of that Google Ads account; nothing to read
        created = r.get("created_at")
        row = {
            "campaign_id": r.get("campaign_id"),
            "platform": platform_name,
            "name": r.get("display_name") or "Campaign",
            "headline": r.get("headline", ""),
            "primary_text": r.get("primary_text", ""),
            "image_url": r.get("image_url", ""),
            # The budget the CLIENT typed, not the ad spend Meta received. The service
            # fee comes OUT of the stated budget, so a ₦20,000 budget creates a
            # ₦18,000 ad set — and showing that ₦18,000 back reads as money going
            # missing. charged_upfront_ngn is the exact figure debited from the wallet
            # at launch, so it wins when present; otherwise it's reconstructed from the
            # markup stamped on the record (legacy records carry none, hence the
            # LEGACY_AD_SPEND_MARKUP fallback billing.py already uses).
            "budget_ngn": (round(float(r.get("budget_ngn") or 0) * C.AD_SPEND_MARKUP, 2)
                           if r.get("google_billing") == "own" else C.stated_budget_from_record(r)),
            # What Meta actually received, kept for anything that needs the real spend.
            "ad_spend_ngn": r.get("budget_ngn"),
            "goal": r.get("goal", ""),
            "city": r.get("city", ""),
            # Where leads for this campaign land, so the user can find their conversations.
            # Empty on legacy campaigns (pre-wa.me routing) — the UI flags those.
            "whatsapp_number": r.get("whatsapp_number") or "",
            # Where this campaign actually pointed. Campaigns from before non-WhatsApp
            # destinations existed carry neither field and were all WhatsApp.
            "destination_type": r.get("destination_type") or "whatsapp",
            "destination_link": r.get("destination_link") or "",
            # Real last-known state (see the toggle endpoint below, which persists
            # this on every activate/pause) — "paused" only as the default for a
            # campaign that's never been toggled, which really is accurate: every
            # campaign is created PAUSED (Meta) / DISABLE (TikTok). This is the
            # fallback when with_metrics is off or a live delivery read fails below;
            # "status" used to be hardcoded to "paused" unconditionally, which kept
            # showing a PAUSED badge and the wrong play/pause icon on a campaign
            # that WAS actually running, whenever the live metrics fetch for that
            # row didn't come back (e.g. the whole class of TikTok reporting
            # failures fixed in the commit right before this one).
            "status": r.get("status", "paused"),
            "created_at": created.isoformat() if hasattr(created, "isoformat") else created,
            # Only a link into the brand's OWN ad account. Meta, TikTok and URI-run
            # Google campaigns live in URI's accounts, which clients must not be
            # pointed at (or shown the account id of).
            "ads_manager_url": (google_flow.ads_url(r.get("customer_id", ""))
                                if is_google and google_own else ""),
            "metrics": None,
        }
        if is_google:
            row["placement"] = r.get("placement") or "search"
            # the plan's picture, so a Display / YouTube ad's card shows it
            row["image_url"] = row["image_url"] or r.get("image_url", "")
        if is_google and r.get("detached_at"):
            row["status"] = "not managed by uri"
            row["detached"] = True
        if adapter and r.get("campaign_id"):
            try:
                summary = await adapter.fetch_campaign_summary(r["campaign_id"])
                # A campaign can be deleted by means we never see (directly in Ads
                # Manager, or a manual cleanup) — once the platform itself reports
                # it as gone, drop our own record too instead of showing a stale
                # "Deleted" ghost card forever. This is the ONLY status we self-heal
                # on; everything else (paused/active/in review/etc.) still renders.
                if summary["delivery"] == "Deleted":
                    await db[collection].delete_one({"campaign_id": r["campaign_id"]})
                    return None
                row["status"] = summary["delivery"].lower()
                if is_google:
                    row["serving_note"] = google_flow.serving_note(summary)
                elif summary.get("delivery_note"):
                    # TikTok: switched on, but in review / rejected / out of balance. The
                    # card renders serving_note for any platform.
                    row["serving_note"] = summary["delivery_note"]
                # A wa.me link ad reports 0 conversations forever — Meta only fires
                # the conversation metric for native Click-to-WhatsApp. Rendering that
                # raw would tell a client their ad produced nothing when the truth is
                # we cannot see it, so the count is suppressed to null and the reason
                # travels with it (see measurability.py).
                reportable = M.conversations_reportable(r)
                row["conversations_reportable"] = reportable
                # measurable / unmeasurable / unknown — callers must distinguish
                # "this ad can't be counted" from "we don't know about this old one".
                row["conversations_state"] = M.conversation_state(r)
                row["conversations_unreportable_reason"] = (
                    "" if reportable else M.unreportable_reason(r)
                )
                row["metrics"] = {
                    "spend_ngn": round(summary["spend_ngn"], 2),
                    "conversations": M.conversation_count(r, summary["conversations"]),
                    "cost_per_conversation_ngn": (
                        round(summary["cost_per_conversation_ngn"], 2)
                        if reportable and summary["cost_per_conversation_ngn"] is not None
                        else None
                    ),
                    "impressions": summary["impressions"],
                    "reach": summary["reach"],
                    # TikTok only (other adapters don't report them): real clicks and what each
                    # cost, shown instead of the WhatsApp-conversation boxes a link ad can't fill.
                    "clicks": summary.get("clicks"),
                    "cost_per_click_ngn": (
                        round(summary["cost_per_click_ngn"], 2)
                        if summary.get("cost_per_click_ngn") is not None else None
                    ),
                    "delivery": summary["delivery"],
                    # What the badge shows when it differs from the on/off state (e.g.
                    # "In review" while delivery is "Active"). Empty = same as delivery.
                    "delivery_display": summary.get("delivery_display") or summary["delivery"],
                    "ends_at": summary["ends_at"],
                }
                from .billing import refund_status
                row["refund"] = refund_status(r, summary["spend_ngn"], summary["ends_at"])
            except Exception as e:
                print(f"[campaigns] metrics failed for {r.get('campaign_id')}: {e}", flush=True)
                if is_google:
                    # Don't fall back to "paused": that hid a campaign that was running.
                    row["status"] = "status unavailable"
                    row["serving_note"] = "Couldn't reach Google to check this campaign. Press Refresh in a minute."
        return row

    # Every campaign's live numbers used to be fetched one after another, so the page
    # took as long as the brand's whole campaign history. Fetch them concurrently
    # (bounded, to stay well inside Meta/TikTok/Google rate limits); order and per-row
    # behaviour are unchanged.
    import asyncio

    _sem = asyncio.Semaphore(8)

    async def _bounded(platform_name, r):
        async with _sem:
            return await _row(platform_name, r)

    rows = await asyncio.gather(*[
        _bounded(platform_name, r)
        for platform_name, r in ([("meta", r) for r in meta_records] + [("tiktok", r) for r in tiktok_records]
                                 + [("google", r) for r in google_records])
    ])
    out = [row for row in rows if row is not None]

    out.sort(key=lambda row: row.get("created_at") or "", reverse=True)
    return {"campaigns": out}


@router.get("/dashboard/home")
async def dashboard_home(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """The Home surface (DASH-PRD-01 §4) — the four questions in ONE call.

    One request on purpose. §11 requires the delta to answer before anything heavy
    renders, on a mid-range Android over constrained data; four round trips to
    assemble one screen is the thing that makes a dashboard feel broken there.

    Reuses meta_campaigns() rather than re-reading the platform: the metrics fetch,
    the deleted-campaign self-heal and the conversation-suppression rule all live
    there already, and a second copy would drift from it.
    """
    from . import dashboard as D

    brand_id = brand_ctx.get("brand_id")
    user_id = brand_ctx.get("user_id") or ""

    # Read the previous visit BEFORE recording this one, or opening Home would clear
    # the very delta the client came to see.
    last_seen = await D.read_last_seen(db, brand_id)

    campaigns = (await meta_campaigns(db=db, brand_ctx=brand_ctx, with_metrics=True))["campaigns"]

    balance = 0.0
    if brand_id:
        balance = await WalletService(MongoWalletStore(db)).get_balance(brand_id)

    credits: Optional[int] = None
    if user_id:
        try:
            from app.services.CreditService import credit_service
            credits = (await credit_service.get_credit_balance(user_id)).credits_remaining
        except Exception as e:
            # Credits are context, not one of the four questions — a failure here
            # must not cost the client the whole screen.
            print(f"[dashboard] credit balance unavailable: {e}", flush=True)

    money = D.money_line(balance, credits)
    result = {
        "since_you_last_looked": D.since_you_last_looked(campaigns, last_seen),
        "live_campaigns": D.live_campaign_strip(campaigns),
        "money": money,
        "suggestions": D.build_suggestions(campaigns, money),
        # §12 — a brand-new client must get an action, never a screen of zeros. The
        # frontend needs to know which of the two it is rendering.
        "is_first_run": not campaigns,
    }

    await D.mark_seen(db, brand_id)
    return result


@router.get("/admin/intelligence/records")
async def intelligence_records(
    limit: int = 50,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
) -> dict:
    """Recent decision records, newest first — the list the Inspector opens from.

    Admin-only and never client-facing (§4.5): these carry other businesses'
    reasoning and performance.
    """
    from .campaign_record import RECORDS

    _require_ads_admin(token)
    try:
        records = await db[RECORDS].find({}, {"_id": 0}).sort("created_at", -1).to_list(length=limit)
    except Exception as e:
        print(f"[Intelligence] record list failed: {e}", flush=True)
        records = []
    return {"records": records}


@router.get("/admin/intelligence/campaign/{campaign_id}")
async def intelligence_campaign_inspector(
    campaign_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
) -> dict:
    """Campaign Inspector (CI-SPEC-01 §4.1) — one campaign's full decision history.

    Answers "why did this campaign do what it did?" without reading logs: what Jane
    decided, every plan she generated including the ones the client rejected, which
    corpus records shaped it at what version, what the client changed, and the results.

    Admin-only and NOT client-facing (§4.5): it carries the reasoning behind a plan,
    which is fine to explain to a client in words but is not a surface to hand them.
    """
    from .campaign_record import RECORDS

    _require_ads_admin(token)
    record = await db[RECORDS].find_one({"campaign_id": campaign_id}, {"_id": 0})
    if not record:
        raise HTTPException(
            status_code=404,
            detail="No decision record — this campaign ran before capture shipped, "
                   "or its record was never written.",
        )
    return record


@router.post("/admin/intelligence/backfill-results")
async def intelligence_backfill_results(
    limit: int = 200,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
) -> dict:
    """Pull results from Meta for every record that has none (CI-SPEC-01 §1.6).

    This is the retroactive half: campaigns that ran before capture shipped can still
    be completed from the API, which is exactly why decisions were urgent and results
    were not. Safe to re-run — it writes `results` and touches nothing else, so the
    decisions stay immutable.
    """
    from app.core.config import settings

    from .adapters.meta import MetaAdPlatformAdapter
    from .campaign_record import backfill_all_missing

    _require_ads_admin(token)
    if not (settings.META_AD_ACCOUNT_ID and settings.META_ADS_ACCESS_TOKEN):
        raise HTTPException(status_code=400, detail="Meta ads not configured")
    adapter = MetaAdPlatformAdapter(db, access_token=settings.META_ADS_ACCESS_TOKEN)
    return await backfill_all_missing(db, adapter, limit=limit)


@router.get("/admin/intelligence/bucket")
async def intelligence_bucket_explorer(
    business_category: str = "",
    city: str = "",
    budget_tier: str = "",
    platform: str = "meta",
    dimension: str = "creative_format",
    include_exploration: bool = True,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
) -> dict:
    """Bucket Explorer (CI-SPEC-01 §4.2) — what the data says for one bucket.

    The sample-size rules are enforced in buckets.compare(), not here and not in a
    frontend: below ten campaigns it returns counts and NO ranking at all. §2.4 is
    explicit that a claim below threshold must be impossible to surface rather than
    discouraged, and a ranking shipped with a warning attached is still a ranking on
    screen.

    Admin-only, and deliberately unreachable from any client surface (§4.5) — it holds
    other businesses' performance data.
    """
    from . import buckets as B

    _require_ads_admin(token)
    records = await B.load_bucket(
        db, business_category=business_category, city=city,
        budget_tier=budget_tier, platform=platform,
        include_exploration=include_exploration,
    )
    return {
        "bucket": {"business_category": business_category, "city": city,
                   "budget_tier": budget_tier, "platform": platform},
        "headline": B.headline_metrics(records),
        "comparison": B.compare(records, dimension),
    }


class ConfirmDefaultBody(BaseModel):
    business_category: str = ""
    city: str = ""
    budget_tier: str = ""
    platform: str = "meta"
    dimension: str = "creative_format"


@router.get("/admin/intelligence/proposed-defaults")
async def intelligence_proposed_defaults(
    business_category: str = "",
    city: str = "",
    budget_tier: str = "",
    platform: str = "meta",
    dimension: str = "creative_format",
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
) -> dict:
    """What a bucket suggests Jane's default should be (CI-SPEC-01 §4.4).

    A PROPOSAL, never an applied change. The bar is 30 campaigns and a real margin —
    biasing what every future client gets is heavier than putting a number on an
    internal screen, and two options a few naira apart is a coin toss dressed as a
    finding.
    """
    from . import buckets as B

    _require_ads_admin(token)
    records = await B.load_bucket(
        db, business_category=business_category, city=city,
        budget_tier=budget_tier, platform=platform,
    )
    return B.propose_defaults(records, dimension)


@router.post("/admin/intelligence/confirm-default")
async def intelligence_confirm_default(
    body: ConfirmDefaultBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
) -> dict:
    """Adopt a proposed default — the human confirmation §4.4 requires.

    Re-derives the proposal server-side rather than trusting one posted in: a default
    must be adopted on evidence that exists at the moment of confirmation, not on a
    figure a caller supplies.
    """
    from . import buckets as B

    _require_ads_admin(token)
    bucket = {"business_category": body.business_category, "city": body.city,
              "budget_tier": body.budget_tier, "platform": body.platform}
    records = await B.load_bucket(db, **bucket)
    proposed = B.propose_defaults(records, body.dimension)
    if not proposed.get("proposal"):
        raise HTTPException(
            status_code=409,
            detail=proposed.get("message") or "No proposal qualifies for this bucket yet.",
        )
    actor = ((token.get("claims", {}) or {}).get("email") or "unknown").lower()
    stored = await B.confirm_default(db, bucket=bucket, proposal=proposed["proposal"],
                                     confirmed_by=actor)
    return {"confirmed": bool(stored), "default": stored.get("value"),
            "evidence": proposed["proposal"]}


@router.get("/admin/intelligence/digest")
async def intelligence_weekly_digest(
    days: int = 7,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
) -> dict:
    """Weekly Intelligence Digest (CI-SPEC-01 §4.3) — only what actually changed.

    Nobody opens the Bucket Explorer weekly, so this brings the few things that moved.
    It reports ONLY items that crossed a threshold or diverged materially: §4.3 is
    explicit that a digest firing every week regardless gets ignored within a month,
    the same precision discipline as client-facing alerts. An empty digest is the
    correct output for a quiet week.
    """
    from datetime import datetime, timedelta, timezone

    from . import buckets as B
    from .campaign_record import RECORDS

    _require_ads_admin(token)
    since = datetime.now(timezone.utc) - timedelta(days=days)
    try:
        recent = await db[RECORDS].find({"created_at": {"$gte": since}}, {"_id": 0}).to_list(length=2000)
    except Exception as e:
        print(f"[Digest] query failed: {e}", flush=True)
        recent = []

    items: list[dict] = []

    # Defaults that look wrong — a field most clients in a category edit.
    edits: dict[tuple, int] = {}
    totals: dict[str, int] = {}
    for r in recent:
        category = (r.get("context") or {}).get("business_category") or "other"
        totals[category] = totals.get(category, 0) + 1
        for mod in (r.get("modifications") or []):
            edits[(category, mod.get("field"))] = edits.get((category, mod.get("field")), 0) + 1
    for (category, field), count in edits.items():
        seen = totals.get(category, 0)
        if seen >= 5 and count / seen >= 0.5:
            items.append({
                "kind": "default_looks_wrong",
                "text": f"{round(100 * count / seen)}% of {category} clients changed the "
                        f"{field} — the default is likely wrong for this category.",
            })

    # Buckets approaching a threshold, so a claim can be anticipated rather than
    # discovered after the fact.
    counts: dict[tuple, int] = {}
    for r in recent:
        ctx = r.get("context") or {}
        counts[(ctx.get("business_category"), ctx.get("city"), ctx.get("budget_tier"))] = (
            counts.get((ctx.get("business_category"), ctx.get("city"), ctx.get("budget_tier")), 0) + 1
        )
    for (category, city, tier), count in counts.items():
        if B.OBSERVE_MIN <= count < B.BIAS_MIN:
            items.append({
                "kind": "approaching_threshold",
                "text": f"{category} / {city} / {tier}: {count} campaigns. "
                        f"{B.BIAS_MIN - count} more to bias defaults.",
            })

    # Exploration reserve (§2.5) — without it the system finds a local optimum in
    # about three months and stays there.
    if recent:
        share = sum(1 for r in recent if r.get("exploration")) / len(recent)
        if share < 0.10:
            items.append({
                "kind": "exploration_low",
                "text": f"{round(100 * share)}% of campaigns were exploration — "
                        f"below the 15% target, so the data is narrowing.",
            })

    return {"window_days": days, "campaigns": len(recent), "items": items}


class CampaignStatusBody(BaseModel):
    active: bool


class ExtendBody(BaseModel):
    days: int = 7
    # Extending an ad set that has already ended resumes SPENDING. Never implied.
    confirm: bool = False


@router.get("/meta/campaigns/{campaign_id}/extend-quote")
async def extend_quote(
    campaign_id: str,
    days: int = 7,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """What keeping this campaign running would cost — before anything is charged.

    Meta and TikTok both handled (2026-09-25) — the route stays named
    /meta/campaigns/... for backwards compatibility, same as the other
    dual-platform endpoints in this file.
    """
    from app.core.config import settings

    from .extend import ExtendError, new_end_time, quote
    from .store import MongoWalletStore
    from .wallet import WalletService

    record, is_tiktok = await _live_campaign(db, campaign_id, brand_ctx.get("brand_id"))

    if is_tiktok:
        from .adapters.tiktok import TikTokAdsAdapter, TikTokAdsAPIError

        if not (settings.TIKTOK_ADS_ADVERTISER_ID and settings.TIKTOK_ADS_ACCESS_TOKEN):
            raise HTTPException(status_code=400, detail="TikTok ads not configured")
        adapter = TikTokAdsAdapter(db, advertiser_id=settings.TIKTOK_ADS_ADVERTISER_ID, access_token=settings.TIKTOK_ADS_ACCESS_TOKEN)
        try:
            sched = await adapter.fetch_adgroup_schedule(campaign_id)
        except TikTokAdsAPIError as e:
            _raise_http_for_tiktok_error(e)

        markup = 1.0  # TikTok pays no URI fee, so an extension costs exactly its ad spend
        try:
            q = quote(sched["daily_ngn"], days, markup,
                      floor=C.HARD_FLOOR_DAILY_NGN["tiktok"], platform_name="TikTok")
        except ExtendError as e:
            raise HTTPException(status_code=400, detail=str(e))

        balance = await WalletService(MongoWalletStore(db)).get_balance(record["business_id"])
        return {
            **q,
            "campaign_id": campaign_id,
            "current_end_time": sched["end_time"],
            "new_end_time": new_end_time(sched["end_time"], days).isoformat(),
            "has_ended": sched["has_ended"],
            "wallet_balance_ngn": balance,
            "affordable": balance >= q["total_due_ngn"],
        }

    from .adapters.meta import MetaAdPlatformAdapter, MetaAPIError

    adapter = MetaAdPlatformAdapter(db, access_token=settings.META_ADS_ACCESS_TOKEN)
    try:
        sched = await adapter.fetch_adset_schedule(campaign_id)
    except MetaAPIError as e:
        raise HTTPException(status_code=502, detail="We couldn't load this campaign from Meta just now. "
                                                    f"{_said(e)}")

    markup = float(record.get("ad_spend_markup") or C.LEGACY_AD_SPEND_MARKUP)
    try:
        q = quote(sched["daily_ngn"], days, markup)
    except ExtendError as e:
        raise HTTPException(status_code=400, detail=str(e))

    balance = await WalletService(MongoWalletStore(db)).get_balance(record["business_id"])
    return {
        **q,
        "campaign_id": campaign_id,
        "current_end_time": sched["end_time"],
        "new_end_time": new_end_time(sched["end_time"], days).isoformat(),
        "has_ended": (sched.get("effective_status") or "").upper() in
                     ("CAMPAIGN_PAUSED", "ADSET_PAUSED", "PAUSED", "COMPLETED"),
        "wallet_balance_ngn": balance,
        "affordable": balance >= q["total_due_ngn"],
    }


@router.post("/meta/campaigns/{campaign_id}/extend")
async def extend_campaign(
    campaign_id: str,
    body: ExtendBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Keep a campaign running past the date it was set to end.

    Keeps the campaign id, the ad set, the creative and everything the platform has
    learned about who responds — only the end date (and, on TikTok, the budget —
    see extend_adgroup's own docstring for why) moves. Starting a replacement
    campaign instead throws that learning away, which is worst for exactly the
    campaigns worth continuing.

    Order matters and mirrors the launch: the wallet is checked first so the common
    failure is a clean refusal, the platform is extended next, and the client is
    charged only once it has confirmed the new end date. Nobody pays for delivery
    they did not get. Meta and TikTok both handled (2026-09-25).
    """
    from datetime import datetime, timezone

    from app.core.config import settings

    from .extend import ExtendError, new_end_time, quote
    from .store import MongoWalletStore
    from .wallet import InsufficientFundsError, WalletService

    brand_id = brand_ctx.get("brand_id")
    record, is_tiktok = await _live_campaign(db, campaign_id, brand_id)
    if not body.confirm:
        raise HTTPException(
            status_code=400,
            detail="Extending restarts spending on this campaign — confirm to go ahead.",
        )
    wallet = WalletService(MongoWalletStore(db))

    if is_tiktok:
        from .adapters.tiktok import TikTokAdsAdapter, TikTokAdsAPIError

        if not (settings.TIKTOK_ADS_ADVERTISER_ID and settings.TIKTOK_ADS_ACCESS_TOKEN):
            raise HTTPException(status_code=400, detail="TikTok ads not configured")
        adapter = TikTokAdsAdapter(db, advertiser_id=settings.TIKTOK_ADS_ADVERTISER_ID, access_token=settings.TIKTOK_ADS_ACCESS_TOKEN)
        try:
            sched = await adapter.fetch_adgroup_schedule(campaign_id)
        except TikTokAdsAPIError as e:
            _raise_http_for_tiktok_error(e)

        markup = 1.0  # TikTok pays no URI fee, so an extension costs exactly its ad spend
        try:
            q = quote(sched["daily_ngn"], body.days, markup,
                      floor=C.HARD_FLOOR_DAILY_NGN["tiktok"], platform_name="TikTok")
        except ExtendError as e:
            raise HTTPException(status_code=400, detail=str(e))

        balance = await wallet.get_balance(record["business_id"])
        if balance < q["total_due_ngn"]:
            raise HTTPException(
                status_code=402,
                detail=f"₦{q['total_due_ngn']:,.0f} needed to run {body.days} more day(s) at "
                       f"₦{q['daily_ngn']:,.0f}/day — your wallet has ₦{balance:,.0f}. Top up first.",
            )

        ends_at = new_end_time(sched["end_time"], body.days)
        # Both fields move together — see extend_adgroup's own docstring for why
        # pushing only the end date would spread the SAME total budget thinner
        # rather than actually buying more delivery on a BUDGET_MODE_TOTAL ad group.
        new_budget = round(sched["budget_ngn"] + q["ad_spend_ngn"], 2)
        try:
            confirmed = await adapter.extend_adgroup(sched["adgroup_id"], new_budget, ends_at)
        except TikTokAdsAPIError as e:
            raise HTTPException(status_code=502, detail=f"The new end date wasn't saved. {_said(e)}")

        try:
            await wallet.charge_ad_spend(record["business_id"], q["total_due_ngn"],
                                         campaign_id=campaign_id)
        except InsufficientFundsError:
            raise HTTPException(
                status_code=402,
                detail="The campaign was extended but your wallet could not cover it — "
                       "top up now, or pause the campaign to stop it spending.",
            )

        await db["jane_ads_tiktok_campaigns"].update_one(
            {"campaign_id": campaign_id},
            {"$inc": {"charged_upfront_ngn": q["total_due_ngn"]},
             "$push": {"extensions": {
                 "days": body.days, "daily_ngn": q["daily_ngn"],
                 "charged_ngn": q["total_due_ngn"], "new_end_time": ends_at.isoformat(),
                 "at": datetime.now(timezone.utc),
             }}},
        )
        return {
            "campaign_id": campaign_id,
            "extended_by_days": body.days,
            "charged_ngn": q["total_due_ngn"],
            "end_time": confirmed.get("end_time"),
            "wallet_balance_ngn": await wallet.get_balance(record["business_id"]),
            "note": "Same campaign, same creative — it keeps everything TikTok has learned. "
                    "It runs until this date unless you pause it.",
        }

    from .adapters.meta import MetaAdPlatformAdapter, MetaAPIError

    adapter = MetaAdPlatformAdapter(db, access_token=settings.META_ADS_ACCESS_TOKEN)
    try:
        sched = await adapter.fetch_adset_schedule(campaign_id)
    except MetaAPIError as e:
        raise HTTPException(status_code=502, detail="We couldn't load this campaign from Meta just now. "
                                                    f"{_said(e)}")

    markup = float(record.get("ad_spend_markup") or C.LEGACY_AD_SPEND_MARKUP)
    try:
        q = quote(sched["daily_ngn"], body.days, markup)
    except ExtendError as e:
        raise HTTPException(status_code=400, detail=str(e))

    balance = await wallet.get_balance(record["business_id"])
    if balance < q["total_due_ngn"]:
        raise HTTPException(
            status_code=402,
            detail=f"₦{q['total_due_ngn']:,.0f} needed to run {body.days} more day(s) at "
                   f"₦{q['daily_ngn']:,.0f}/day — your wallet has ₦{balance:,.0f}. Top up first.",
        )

    ends_at = new_end_time(sched["end_time"], body.days)
    try:
        # Every ad set: a campaign testing several ads would otherwise keep running only
        # its first ad while the others stopped on the old end date.
        confirmed = None
        for adset_id in sched.get("adset_ids") or [sched["adset_id"]]:
            done = await adapter.extend_adset(adset_id, ends_at)
            confirmed = confirmed or done
    except MetaAPIError as e:
        # A deleted/archived ad set cannot be edited at all (subcode 1487056) — Meta
        # says only the name may change. There is nothing to continue, so say what to
        # do instead rather than surfacing a raw platform error. Live-caught.
        if "1487056" in str(e) or "deleted" in str(e).lower():
            raise HTTPException(
                status_code=409,
                detail="This campaign has been deleted on Meta, so it cannot be "
                       "continued. Describe it to Jane again to run a new one.",
            )
        raise HTTPException(status_code=502, detail=f"The new end date wasn't saved. {_said(e)}")

    # Only now. Meta has confirmed the campaign runs longer, so the client is paying
    # for delivery that exists.
    try:
        await wallet.charge_ad_spend(record["business_id"], q["total_due_ngn"],
                                     campaign_id=campaign_id)
    except InsufficientFundsError:
        # The balance moved between the check and here. The campaign IS extended, so
        # say so plainly rather than pretending nothing happened — the alternative is
        # a client who sees delivery they were never billed for and cannot explain.
        raise HTTPException(
            status_code=402,
            detail="The campaign was extended but your wallet could not cover it — "
                   "top up now, or pause the campaign to stop it spending.",
        )

    await db["jane_ads_meta_campaigns"].update_one(
        {"campaign_id": campaign_id},
        {"$inc": {"charged_upfront_ngn": q["total_due_ngn"]},
         "$push": {"extensions": {
             "days": body.days, "daily_ngn": q["daily_ngn"],
             "charged_ngn": q["total_due_ngn"], "new_end_time": ends_at.isoformat(),
             "at": datetime.now(timezone.utc),
         }}},
    )
    return {
        "campaign_id": campaign_id,
        "extended_by_days": body.days,
        "charged_ngn": q["total_due_ngn"],
        "end_time": confirmed.get("end_time"),
        "wallet_balance_ngn": await wallet.get_balance(record["business_id"]),
        "note": "Same campaign, same creative — it keeps everything Meta has learned. "
                "It runs until this date unless you pause it.",
    }


class LiveTargetingBody(BaseModel):
    edits: dict = Field(default_factory=dict)
    # The fingerprint of the targeting the client was looking at. A mismatch means
    # somebody changed the ad set in between, and their change is not ours to discard.
    baseline: str = ""


async def _live_campaign(db, campaign_id: str, brand_id: str) -> tuple[dict, bool]:
    """Looks a live campaign up across both platform collections and says which
    one it's on — same dual-collection pattern set_meta_campaign_status already
    uses, extended here now that TikTok has real live targeting to read/edit
    too (2026-09-25). Returns (record, is_tiktok)."""
    record = await db["jane_ads_meta_campaigns"].find_one({"campaign_id": campaign_id})
    if record and record.get("brand_id") == brand_id:
        return record, False
    record = await db["jane_ads_tiktok_campaigns"].find_one({"campaign_id": campaign_id})
    if record and record.get("brand_id") == brand_id:
        return record, True
    from . import google_flow
    if await google_flow.find_record(db, campaign_id, brand_id):
        raise HTTPException(
            status_code=400,
            detail="Changing the audience or the end date isn't available for Google Search campaigns yet. "
                   "You can pause it, turn it back on, or delete it and launch a new one.",
        )
    raise HTTPException(status_code=404, detail="Campaign not found")


_TIKTOK_LEARNING_WARNING = (
    "Changing who this ad targets while it's already running can affect delivery for "
    "a while as TikTok's system adjusts to the new audience."
)


@router.get("/meta/campaigns/{campaign_id}/targeting")
async def get_live_targeting(
    campaign_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Who a LIVE campaign is currently targeting, read fresh from the platform.

    Campaign Management PRD §19, "Audience or geography edit" — the only row of that
    action matrix implemented here. Meta and TikTok both handled now (2026-09-25) —
    the route stays named /meta/campaigns/... for backwards compatibility, same as
    the campaign list and status-toggle endpoints already do.
    """
    from app.core.config import settings

    from .live_edit import targeting_fingerprint

    _, is_tiktok = await _live_campaign(db, campaign_id, brand_ctx.get("brand_id"))

    if is_tiktok:
        from .adapters.tiktok import TikTokAdsAdapter, TikTokAdsAPIError
        from .live_edit import describe_live_tiktok

        if not (settings.TIKTOK_ADS_ADVERTISER_ID and settings.TIKTOK_ADS_ACCESS_TOKEN):
            raise HTTPException(status_code=400, detail="TikTok ads not configured")
        adapter = TikTokAdsAdapter(db, advertiser_id=settings.TIKTOK_ADS_ADVERTISER_ID, access_token=settings.TIKTOK_ADS_ACCESS_TOKEN)
        try:
            live = await adapter.fetch_adgroup_targeting(campaign_id)
        except TikTokAdsAPIError as e:
            _raise_http_for_tiktok_error(e)

        delivering = (live.get("operation_status") or "").upper() == "ENABLE"
        fields = await describe_live_tiktok(
            live["targeting"], settings.TIKTOK_ADS_ADVERTISER_ID, settings.TIKTOK_ADS_ACCESS_TOKEN)
        return {
            "campaign_id": campaign_id,
            "adset_id": live["adgroup_id"],
            "effective_status": live.get("operation_status"),
            "fields": fields,
            "baseline": targeting_fingerprint(live["targeting"]),
            "delivering": delivering,
            "learning_warning": _TIKTOK_LEARNING_WARNING if delivering else "",
        }

    from .adapters.meta import MetaAdPlatformAdapter, MetaAPIError
    from .live_edit import LEARNING_WARNING, describe_live

    adapter = MetaAdPlatformAdapter(db, access_token=settings.META_ADS_ACCESS_TOKEN)
    try:
        live = await adapter.fetch_adset_targeting(campaign_id)
    except MetaAPIError as e:
        raise HTTPException(status_code=502, detail="We couldn't load this campaign from Meta just now. "
                                                    f"{_said(e)}")

    delivering = (live.get("effective_status") or "").upper() == "ACTIVE"
    return {
        "campaign_id": campaign_id,
        "adset_id": live["adset_id"],
        "effective_status": live.get("effective_status"),
        "fields": describe_live(live["targeting"]),
        # What the edit must be built on. Sent back with the PATCH.
        "baseline": targeting_fingerprint(live["targeting"]),
        "delivering": delivering,
        "learning_warning": LEARNING_WARNING if delivering else "",
    }


@router.patch("/meta/campaigns/{campaign_id}/targeting")
async def edit_live_targeting(
    campaign_id: str,
    body: LiveTargetingBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Change who a LIVE campaign targets.

    The sequence is fixed and every step earns its place (PRD §20):

    1. Re-read the platform's CURRENT targeting and check it still matches the
       baseline the client was shown. A mismatch is 409 — someone edited it in Ads
       Manager and we do not overwrite people's work (D45/CM17).
    2. Validate the edit against the platform without changing anything (Meta only —
       see build_tiktok_targeting_edit/update_adgroup_targeting's own docstrings for
       why TikTok has no equivalent dry-run step).
    3. Write it.
    4. Re-read and report from what the platform actually holds. An ack is not an
       effect (CM13).

    Meta: interests, age, gender, placement and locations. TikTok: locations, age and
    gender only (no interests/placement equivalent — see live_edit.py's
    TIKTOK_EDITABLE). Budget, schedule, objective and bid strategy are separate action
    families on both platforms and are refused here.
    """
    from datetime import datetime, timezone

    from app.core.config import settings

    from .live_edit import targeting_fingerprint

    brand_id = brand_ctx.get("brand_id")
    record, is_tiktok = await _live_campaign(db, campaign_id, brand_id)
    if not body.edits:
        raise HTTPException(status_code=400, detail="No edits supplied.")

    if is_tiktok:
        from .adapters.tiktok import TikTokAdsAdapter, TikTokAdsAPIError
        from .live_edit import build_tiktok_targeting_edit, describe_live_tiktok

        if not (settings.TIKTOK_ADS_ADVERTISER_ID and settings.TIKTOK_ADS_ACCESS_TOKEN):
            raise HTTPException(status_code=400, detail="TikTok ads not configured")
        adapter = TikTokAdsAdapter(db, advertiser_id=settings.TIKTOK_ADS_ADVERTISER_ID, access_token=settings.TIKTOK_ADS_ACCESS_TOKEN)
        try:
            live = await adapter.fetch_adgroup_targeting(campaign_id)
        except TikTokAdsAPIError as e:
            _raise_http_for_tiktok_error(e)

        current = live["targeting"]
        fingerprint = targeting_fingerprint(current)
        if body.baseline and body.baseline != fingerprint:
            raise HTTPException(
                status_code=409,
                detail="This campaign's targeting was changed somewhere else since you "
                       "opened it. Reload to see the current settings before editing.",
            )

        changed, applied, rejections = await build_tiktok_targeting_edit(
            current, body.edits, settings.TIKTOK_ADS_ADVERTISER_ID, settings.TIKTOK_ADS_ACCESS_TOKEN)
        if not applied or changed is None:
            fields = await describe_live_tiktok(
                current, settings.TIKTOK_ADS_ADVERTISER_ID, settings.TIKTOK_ADS_ACCESS_TOKEN)
            return {"campaign_id": campaign_id, "applied": [], "rejected": rejections,
                    "fields": fields, "baseline": fingerprint}

        # No genuine validate_only exists for TikTok's /adgroup/update/ (see
        # update_adgroup_targeting's own docstring) — straight to the real write,
        # same "an ack is not an effect" readback discipline as Meta below.
        try:
            result = await adapter.update_adgroup_targeting(live["adgroup_id"], changed)
        except TikTokAdsAPIError as e:
            fields = await describe_live_tiktok(
                current, settings.TIKTOK_ADS_ADVERTISER_ID, settings.TIKTOK_ADS_ACCESS_TOKEN)
            return {"campaign_id": campaign_id, "applied": [], "fields": fields,
                    "baseline": fingerprint, "rejected": [*rejections, f"TikTok rejected the change: {e}"]}

        confirmed = result.get("targeting") or {}
        await db["jane_ads_live_targeting_edits"].insert_one({
            "campaign_id": campaign_id, "brand_id": brand_id, "adset_id": live["adgroup_id"],
            "fields": applied, "before": current, "after": confirmed,
            "was_delivering": (live.get("operation_status") or "").upper() == "ENABLE",
            "edited_at": datetime.now(timezone.utc),
        })
        confirmed_fields = await describe_live_tiktok(
            confirmed, settings.TIKTOK_ADS_ADVERTISER_ID, settings.TIKTOK_ADS_ACCESS_TOKEN)
        return {
            "campaign_id": campaign_id,
            "applied": applied,
            "rejected": rejections,
            # Reported from what TikTok HOLDS, not from what we sent.
            "fields": confirmed_fields,
            "baseline": targeting_fingerprint(confirmed),
            "verified": True,
        }

    from .adapters.meta import MetaAdPlatformAdapter, MetaAPIError
    from .live_edit import build_targeting_edit, describe_live

    adapter = MetaAdPlatformAdapter(db, access_token=settings.META_ADS_ACCESS_TOKEN)
    try:
        live = await adapter.fetch_adset_targeting(campaign_id)
    except MetaAPIError as e:
        raise HTTPException(status_code=502, detail="We couldn't load this campaign from Meta just now. "
                                                    f"{_said(e)}")

    current = live["targeting"]
    fingerprint = targeting_fingerprint(current)
    if body.baseline and body.baseline != fingerprint:
        raise HTTPException(
            status_code=409,
            detail="This campaign's targeting was changed somewhere else since you "
                   "opened it. Reload to see the current settings before editing.",
        )

    region = (record.get("geo_city") or "") or (record.get("city") or "")
    targeting, applied, rejections = await build_targeting_edit(
        current, body.edits, region, settings.META_ADS_ACCESS_TOKEN)
    if not applied or targeting is None:
        return {"campaign_id": campaign_id, "applied": [], "rejected": rejections,
                "fields": describe_live(current), "baseline": fingerprint}

    try:
        await adapter.update_adset_targeting(live["adset_id"], targeting, validate_only=True)
        # Targeting is the campaign's: every ad set gets it, not just the first.
        other_adsets = [a for a in (live.get("adset_ids") or []) if a != live["adset_id"]]
    except MetaAPIError as e:
        return {"campaign_id": campaign_id, "applied": [], "fields": describe_live(current),
                "baseline": fingerprint, "rejected": [*rejections, f"Meta rejected the change: {e}"]}

    try:
        result = await adapter.update_adset_targeting(live["adset_id"], targeting)
        for adset_id in other_adsets:
            await adapter.update_adset_targeting(adset_id, targeting)
    except MetaAPIError as e:
        # The write may well have landed — a lost response is not a failed write. Re-read
        # rather than retry, because retrying an unknown mutation is how duplicates happen.
        try:
            after = await adapter.fetch_adset_targeting(campaign_id)
            settled = targeting_fingerprint(after["targeting"]) == targeting_fingerprint(targeting)
        except MetaAPIError:
            after, settled = None, False
        raise HTTPException(
            status_code=502 if not settled else 200,
            detail=(f"Meta did not confirm the change ({e}). "
                    + ("Reading it back shows it did apply — reload to confirm."
                       if settled else
                       "Reading it back shows it did NOT apply. Nothing was changed twice; "
                       "check the campaign in Ads Manager before trying again.")),
        )

    confirmed = result.get("targeting") or {}
    await db["jane_ads_live_targeting_edits"].insert_one({
        "campaign_id": campaign_id, "brand_id": brand_id, "adset_id": live["adset_id"],
        "fields": applied, "before": current, "after": confirmed,
        "was_delivering": (live.get("effective_status") or "").upper() == "ACTIVE",
        "edited_at": datetime.now(timezone.utc),
    })
    return {
        "campaign_id": campaign_id,
        "applied": applied,
        "rejected": rejections,
        # Reported from what Meta HOLDS, not from what we sent.
        "fields": describe_live(confirmed),
        "baseline": targeting_fingerprint(confirmed),
        "verified": True,
    }


@router.get("/objectives")
async def list_objectives(platform: str = "meta") -> dict:
    """Meta's campaign objectives, for the picker Jane opens the conversation with.

    Offered in Meta's own words so that what the client chooses here is what Ads
    Manager shows them later — the mismatch that made this necessary was a client
    asking for sales and finding "Objective: Engagement" on their campaign.

    platform="tiktok" swaps in TikTok-accurate blurbs (see objectives.
    choices_for_platform) — the five choices and what they're stored as are
    identical either way, only the explanation underneath each one changes.
    """
    from .objectives import ACTIONS, choices_for_platform, coerce as objectives_coerce, destinations_for

    # The follow-ups ship WITH the choices so the client is never asked a question the
    # answer above has already settled, and the frontend never has to hardcode which
    # question belongs to which objective — that mapping is the backend's (PRD §8).
    return {
        "objectives": [
            {**c,
             "actions": ACTIONS.get(c["value"], []),
             "destinations": destinations_for(objectives_coerce(c["value"]))}
            for c in choices_for_platform(platform == "tiktok")
        ],
    }


class ObjectiveConfigBody(BaseModel):
    objective: str
    destination_type: str = ""
    desired_action: str = ""
    destination_link: str = ""


@router.post("/objectives/validate")
async def validate_objective_config(body: ObjectiveConfigBody) -> dict:
    """Whether this objective/destination/action combination may launch.

    The same check the launch path runs, exposed so the review screen can state the
    problems before the client commits rather than after — and so the frontend cannot
    accidentally define its own, weaker version of the rules.
    """
    from .objectives import clear_incompatible, coerce as objectives_coerce, validate

    objective = objectives_coerce(body.objective)
    if not objective:
        return {"valid": False, "problems": ["Choose a campaign goal."], "keep": {}}

    problems = validate(
        objective,
        destination_type=body.destination_type,
        desired_action=body.desired_action,
        destination_link=body.destination_link,
    )
    return {
        "valid": not problems,
        "objective": objective.value,
        "problems": problems,
        # What survives if the client just changed the objective — the frontend clears
        # the rest rather than submitting an answer to a question that no longer exists.
        "keep": clear_incompatible(objective,
                                   destination_type=body.destination_type,
                                   desired_action=body.desired_action),
    }


@router.post("/meta/campaigns/{campaign_id}/status")
async def set_meta_campaign_status(
    campaign_id: str,
    body: CampaignStatusBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Turn a campaign on or off from the caller's own campaign-management view —
    no Ads Manager needed. Scoped to the caller's active brand so a campaign_id
    can't be toggled by anyone outside the brand that owns it. Going active is the
    one genuinely consequential action here — real budget can start being spent.
    Looks the campaign up across both platform collections — the route stays
    /meta/campaigns/... for backwards compatibility, but a campaign_id could now
    belong to either."""
    from app.core.config import settings
    from .adapters.meta import MetaAdPlatformAdapter, MetaAPIError
    from .adapters.tiktok import TikTokAdsAdapter, TikTokAdsAPIError
    from . import launch_governance as gov

    brand_id = brand_ctx.get("brand_id")
    # Turning a campaign on starts real spend: an admin's decision. Anyone on the
    # brand may still pause one — stopping spend is never the risky direction.
    if body.active:
        await gov.require_launch_role(db, brand_ctx, "turn a campaign on")
    await gov.audit(db, brand_id, campaign_id, "campaign_resume_requested" if body.active else "campaign_pause_requested",
                    brand_ctx.get("user_id") or "")
    from . import google_flow
    google_record = await google_flow.find_record(db, campaign_id, brand_id)
    if google_record:
        if google_record.get("detached_at"):
            raise HTTPException(status_code=409, detail=google_flow.NO_LONGER_MANAGED)
        # A Google campaign, in this brand's own Google Ads account.
        try:
            return await google_flow.GoogleCampaigns(db).set_delivery(campaign_id, body.active)
        except google_flow.GoogleAdsAPIError as e:
            google_flow.raise_http(e)
    record = await db["jane_ads_meta_campaigns"].find_one({"campaign_id": campaign_id})
    is_tiktok = False
    if not record:
        record = await db["jane_ads_tiktok_campaigns"].find_one({"campaign_id": campaign_id})
        is_tiktok = True
    if not record or record.get("brand_id") != brand_id:
        raise HTTPException(status_code=404, detail="Campaign not found")

    if is_tiktok:
        if not (settings.TIKTOK_ADS_ADVERTISER_ID and settings.TIKTOK_ADS_ACCESS_TOKEN):
            raise HTTPException(status_code=400, detail="TikTok ads not configured")
        adapter = TikTokAdsAdapter(db, advertiser_id=settings.TIKTOK_ADS_ADVERTISER_ID, access_token=settings.TIKTOK_ADS_ACCESS_TOKEN)
        try:
            result = await adapter.set_delivery(campaign_id, body.active)
        except TikTokAdsAPIError as e:
            _raise_http_for_tiktok_error(e)
        # Persist the new state — /meta/campaigns' own "status" field used to be a
        # hardcoded "paused" literal for every campaign regardless of this call ever
        # succeeding (live-confirmed: an activated TikTok campaign kept showing a
        # PAUSED badge and a play, not pause, button). That endpoint falls back to
        # this stored value only when a live metrics fetch doesn't return a real
        # delivery status, so it needs to actually reflect the last thing WE did.
        await db["jane_ads_tiktok_campaigns"].update_one(
            {"campaign_id": campaign_id}, {"$set": {"status": "active" if body.active else "paused"}}
        )
        return result

    if not (settings.META_AD_ACCOUNT_ID and settings.META_ADS_ACCESS_TOKEN):
        raise HTTPException(status_code=400, detail="Meta ads not configured")

    adapter = MetaAdPlatformAdapter(db, access_token=settings.META_ADS_ACCESS_TOKEN)
    try:
        result = await adapter.set_delivery(campaign_id, body.active)
    except MetaAPIError as e:
        # Same self-heal the campaign LIST already does, which this endpoint was
        # missing: a campaign deleted on Meta's side (in Ads Manager, or a manual
        # cleanup) left a stale row here, and pausing it surfaced Meta's raw
        # "Deleted campaigns can't be edited" text as a 502 — live-confirmed on a
        # real record. Drop our own row and tell the caller plainly instead.
        if e.subcode == META_DELETED_CAMPAIGN_SUBCODE:
            await db["jane_ads_meta_campaigns"].delete_one({"campaign_id": campaign_id})
            raise HTTPException(
                status_code=410,
                detail="That campaign no longer exists on Meta — it was deleted. "
                       "We've removed it from your list.",
            )
        _raise_http_for_meta_error(e)
    # Same reasoning as the TikTok branch above — /meta/campaigns' "status" field
    # needs a real last-known value to fall back to when live metrics aren't
    # available, not a permanent "paused" literal.
    await db["jane_ads_meta_campaigns"].update_one(
        {"campaign_id": campaign_id}, {"$set": {"status": "active" if body.active else "paused"}}
    )
    return result


# TikTok's spend report only looks back this far, so an older campaign's real spend
# can't be confirmed from it.
_TIKTOK_SPEND_WINDOW_DAYS = 30


async def _spend_before_delete(adapter, record: dict, window_days: Optional[int] = None) -> Optional[float]:
    """The campaign's real spend, read while it still exists. None means nothing can be
    refunded automatically. A failed read stops the delete: once it's gone the spend
    can't be read, and guessing could hand back money that was already spent."""
    if not record.get("charged_upfront_ngn"):
        return None
    if window_days is not None:
        from datetime import datetime, timedelta, timezone
        created = record.get("created_at")
        if not isinstance(created, datetime) or (
                datetime.now(timezone.utc) - created.replace(tzinfo=created.tzinfo or timezone.utc)
                > timedelta(days=window_days)):
            return None
    try:
        return sum(row.spend_ngn for row in await adapter.fetch_per_ad_spend(record["campaign_id"]))
    except Exception as e:
        print(f"[delete] spend read failed for {record['campaign_id']}: {e}", flush=True)
        raise HTTPException(status_code=502, detail="Couldn't confirm what this campaign has spent, "
                                                    "so it wasn't deleted. Please try again.")


async def _remove_and_refund(db, collection: str, campaign_id: str, spent: Optional[float],
                             brand_ctx: dict) -> float:
    """Drop our record and return the unspent budget. Removing the record is the atomic
    step, so two delete requests can't both refund."""
    from . import launch_governance as gov
    from .billing import unspent_refund_ngn
    from .store import MongoWalletStore
    from .wallet import WalletService

    record = await db[collection].find_one_and_delete({"campaign_id": campaign_id})
    if not record or spent is None:
        return 0.0
    amount = unspent_refund_ngn(record, spent)
    if amount <= 0:
        return 0.0
    actor = brand_ctx.get("user_id") or ""
    try:
        await WalletService(MongoWalletStore(db)).refund_ad_spend(record["business_id"], amount, campaign_id)
    except Exception as e:
        await gov.audit(db, brand_ctx.get("brand_id"), campaign_id, "campaign_refund_failed", actor,
                        amount_ngn=amount, error=str(e)[:300])
        raise HTTPException(status_code=500, detail=f"The campaign was deleted, but ₦{amount:,.0f} of unspent "
                                                    "budget couldn't be returned. Please contact support.")
    await gov.audit(db, brand_ctx.get("brand_id"), campaign_id, "campaign_refunded", actor,
                    amount_ngn=amount, spent_ngn=spent)
    return amount


@router.delete("/meta/campaigns/{campaign_id}")
async def delete_meta_campaign(
    campaign_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    brand_ctx: dict = Depends(get_active_brand_context),
) -> dict:
    """Permanently delete a campaign — from the caller's own campaign-management view,
    scoped to their active brand so a campaign_id can't be deleted by anyone outside
    the brand that owns it. Removes it from OUR list too, not just the platform's side.
    Looks the campaign up across both platform collections, same as the status
    endpoint above."""
    from app.core.config import settings
    from .adapters.meta import MetaAdPlatformAdapter, MetaAPIError
    from .adapters.tiktok import TikTokAdsAdapter, TikTokAdsAPIError

    from . import launch_governance as gov

    await gov.require_launch_role(db, brand_ctx, "delete a campaign")
    await gov.audit(db, brand_ctx.get("brand_id"), campaign_id, "campaign_delete_requested", brand_ctx.get("user_id") or "")
    brand_id = brand_ctx.get("brand_id")
    from . import google_flow
    google_record = await google_flow.find_record(db, campaign_id, brand_id)
    if google_record and google_record.get("detached_at"):
        # URI can't reach it any more — this only removes it from URI's list.
        await db[google_flow.GOOGLE_CAMPAIGNS].delete_one({"campaign_id": campaign_id})
        return {"deleted": True, "removed_from_list_only": True}
    if google_record:
        try:
            await google_flow.GoogleCampaigns(db).delete_campaign(campaign_id)
        except google_flow.GoogleAdsAPIError as e:
            google_flow.raise_http(e)
        await db[google_flow.GOOGLE_CAMPAIGNS].delete_one({"campaign_id": campaign_id})
        return {"deleted": True}
    record = await db["jane_ads_meta_campaigns"].find_one({"campaign_id": campaign_id})
    is_tiktok = False
    if not record:
        record = await db["jane_ads_tiktok_campaigns"].find_one({"campaign_id": campaign_id})
        is_tiktok = True
    if not record or record.get("brand_id") != brand_id:
        raise HTTPException(status_code=404, detail="Campaign not found")

    if is_tiktok:
        if not (settings.TIKTOK_ADS_ADVERTISER_ID and settings.TIKTOK_ADS_ACCESS_TOKEN):
            raise HTTPException(status_code=400, detail="TikTok ads not configured")
        adapter = TikTokAdsAdapter(db, advertiser_id=settings.TIKTOK_ADS_ADVERTISER_ID, access_token=settings.TIKTOK_ADS_ACCESS_TOKEN)
        spent = await _spend_before_delete(adapter, record, _TIKTOK_SPEND_WINDOW_DAYS)
        try:
            await adapter.delete_campaign(campaign_id)
        except TikTokAdsAPIError as e:
            _raise_http_for_tiktok_error(e)
        refunded = await _remove_and_refund(db, "jane_ads_tiktok_campaigns", campaign_id, spent, brand_ctx)
        return {"deleted": True, "refunded_ngn": refunded}

    if not (settings.META_AD_ACCOUNT_ID and settings.META_ADS_ACCESS_TOKEN):
        raise HTTPException(status_code=400, detail="Meta ads not configured")

    adapter = MetaAdPlatformAdapter(db, access_token=settings.META_ADS_ACCESS_TOKEN)
    spent = await _spend_before_delete(adapter, record)
    try:
        await adapter.delete_campaign(campaign_id)
    except MetaAPIError as e:
        _raise_http_for_meta_error(e)

    refunded = await _remove_and_refund(db, "jane_ads_meta_campaigns", campaign_id, spent, brand_ctx)
    return {"deleted": True, "refunded_ngn": refunded}


@router.get("/demo", response_class=HTMLResponse)
async def demo_page() -> str:
    return _DEMO_HTML


_DEMO_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>Jane + Ads — Decision Engine</title>
<style>
  :root { --pink:#C2185B; --ink:#111; --muted:#888; --bg:#faf8f7; }
  * { box-sizing:border-box; }
  body { font-family:-apple-system,Segoe UI,Roboto,sans-serif; margin:0; background:var(--bg); color:var(--ink); }
  .wrap { max-width:720px; margin:0 auto; padding:32px 20px 60px; }
  h1 { font-size:22px; margin:0 0 4px; }
  .sub { color:var(--muted); font-size:14px; margin:0 0 24px; }
  .card { background:#fff; border:1px solid #eee; border-radius:14px; padding:20px; margin-bottom:16px; }
  label { display:block; font-size:12px; font-weight:700; color:#555; margin:12px 0 4px; text-transform:uppercase; letter-spacing:.4px; }
  input[type=text], input[type=number], select { width:100%; padding:10px 12px; border:1.5px solid #e0dcd9; border-radius:9px; font-size:14px; }
  .row { display:flex; gap:12px; } .row > div { flex:1; }
  .chk { display:flex; align-items:center; gap:8px; margin-top:14px; font-size:14px; }
  button { margin-top:18px; width:100%; padding:13px; border:none; border-radius:10px;
    background:linear-gradient(135deg,#C2185B,#8E1545); color:#fff; font-weight:800; font-size:15px; cursor:pointer; }
  .examples { display:flex; flex-wrap:wrap; gap:8px; margin-top:10px; }
  .ex { font-size:12px; padding:5px 10px; border:1px solid #e0dcd9; border-radius:20px; background:#fff; cursor:pointer; }
  .out { display:none; }
  .verdict { font-size:18px; font-weight:800; margin:0 0 6px; }
  .why { color:#444; font-style:italic; margin:0 0 16px; }
  .plat { display:flex; justify-content:space-between; align-items:center; padding:12px 14px; border:1.5px solid #C2185B33; background:#fff8fb; border-radius:10px; margin-bottom:8px; }
  .plat b { font-size:15px; } .plat .meta { color:var(--muted); font-size:12px; }
  .sim { display:grid; grid-template-columns:1fr 1fr; gap:10px; margin-top:8px; }
  .kpi { background:#f6f5f3; border-radius:10px; padding:12px; }
  .kpi .n { font-size:20px; font-weight:800; } .kpi .l { font-size:11px; color:var(--muted); text-transform:uppercase; }
  .ok { color:#16a34a; font-weight:700; } .advise { color:var(--pink); font-weight:700; }
  .pill { display:inline-block; font-size:11px; font-weight:700; padding:3px 9px; border-radius:20px; background:#eee; color:#555; text-transform:uppercase; }
  .thinking { font-size:13px; font-weight:700; color:var(--pink); margin:0 0 12px; }
  .steps { list-style:none; padding:0; margin:0 0 18px; counter-reset:s; }
  .steps li { position:relative; padding:9px 12px 9px 40px; margin-bottom:7px; background:#f6f5f3;
    border-left:3px solid var(--pink); border-radius:6px; font-size:13px; color:#333;
    opacity:0; transform:translateY(6px); transition:opacity .3s, transform .3s; }
  .steps li.show { opacity:1; transform:none; }
  .steps li::before { counter-increment:s; content:counter(s); position:absolute; left:10px; top:9px;
    width:20px; height:20px; border-radius:50%; background:var(--pink); color:#fff;
    font-size:11px; font-weight:800; display:flex; align-items:center; justify-content:center; }
  .divider { border:0; border-top:1px dashed #ddd; margin:16px 0; }
  /* Decision-tree diagram */
  .tree-wrap { margin:0 0 16px; }
  .tree-wrap > summary { cursor:pointer; font-weight:800; font-size:14px; color:var(--pink);
    padding:14px 16px; background:#fff; border:1px solid #eee; border-radius:12px; list-style:none; }
  .tree-wrap > summary::-webkit-details-marker { display:none; }
  .tree-wrap[open] > summary { border-radius:12px 12px 0 0; border-bottom:none; }
  .tree { background:#fff; border:1px solid #eee; border-top:none; border-radius:0 0 12px 12px; padding:6px 16px 18px; }
  .lane { border:1.5px dashed var(--pink); border-radius:10px; padding:11px 14px; background:#fff8fb; }
  .lane .tag { display:block; font-size:10px; font-weight:800; letter-spacing:.6px; color:var(--pink); text-transform:uppercase; margin-bottom:3px; }
  .lane .quote { font-style:italic; color:#444; font-size:13px; margin:0; }
  .lane .inputs { display:flex; flex-wrap:wrap; gap:6px; margin-top:8px; }
  .chip { font-size:11px; font-weight:700; padding:3px 9px; border-radius:20px; background:#f0eded; color:#555; }
  .flow { text-align:center; color:var(--muted); font-size:16px; line-height:1; margin:5px 0; }
  .flow small { display:block; font-size:10px; letter-spacing:.4px; text-transform:uppercase; margin-top:2px; }
  .rail { border-top:2px solid var(--pink); text-align:center; margin:12px 0 10px; }
  .rail span { position:relative; top:-9px; background:#fff; padding:0 10px; font-size:10px; font-weight:800;
    letter-spacing:1px; text-transform:uppercase; color:var(--pink); }
  .node { display:flex; gap:11px; padding:10px 12px; border-radius:9px; background:#f6f5f3; margin-bottom:7px; }
  .node .num { flex-shrink:0; width:22px; height:22px; border-radius:50%; background:var(--pink); color:#fff;
    font-size:11px; font-weight:800; display:flex; align-items:center; justify-content:center; }
  .node .body { font-size:13px; color:#222; } .node .body b { color:#111; }
  .branchset { display:flex; flex-wrap:wrap; gap:6px; margin-top:7px; }
  .branch { font-size:11px; font-weight:700; padding:3px 9px; border-radius:6px; border:1px solid #C2185B33;
    background:#fff8fb; color:#333; }
  .branch b { color:var(--pink); }
</style></head>
<body><div class="wrap">
  <h1>Jane + Ads — Decision Engine</h1>
  <p class="sub">Goal first, behaviour next, business type is only a hint — decided per campaign, always explained. Pick a scenario or fill it in; Jane reasons it out live from the real engine.</p>

  <div class="card" id="authCard">
    <label>🔑 Log in to use your real brand playbook, upload your own media, or pick a draft</label>
    <div class="row">
      <div><input type="email" id="authEmail" placeholder="email"/></div>
      <div><input type="password" id="authPassword" placeholder="password"/></div>
    </div>
    <button onclick="doLogin()" style="margin-top:10px">Log in</button>
    <div id="authStatus" style="font-size:12px;color:#888;margin-top:8px"></div>
    <button type="button" onclick="viewLog()" style="margin-top:10px;width:auto;padding:9px 14px;background:#555">📋 View decision log</button>
    <div id="logPanel"></div>
  </div>

  <div class="card" id="oneShotCard" style="border:2px solid #C2185B">
    <label>🎤 Talk to Jane → real ad in Ads Manager (the full flow, one shot)</label>
    <p class="sub" style="margin:2px 0 10px">Type a plain-English ask. Jane understands it, decides the platform, writes the copy, generates the image, and pushes a real campaign to Meta — created PAUSED, zero spend.</p>
    <textarea id="osMsg" rows="2" style="width:100%;box-sizing:border-box;font-size:14px;padding:10px 12px;border:1.5px solid #C2185B55;border-radius:9px;resize:vertical;font-family:inherit;color:#111" placeholder="e.g. I run a skincare brand in Lekki, I want people to discover us, budget 20k">I run a skincare brand in Lekki, I want people to discover us this week, budget 20k</textarea>
    <div class="row">
      <div><label>Business name</label><input type="text" id="osBizName" value="GlowUp Skincare"/></div>
      <div><label>Category (hint)</label><input type="text" id="osCategory" value="skincare"/></div>
    </div>
    <button type="button" onclick="launchFromMessage()" style="margin-top:10px;background:linear-gradient(135deg,#C2185B,#8E1545)">🎤 Jane, make &amp; launch this ad</button>
    <div id="osResult" style="margin-top:12px"></div>
  </div>

  <div class="card" id="metaTestCard">
    <label>🔴 Test REAL Meta ads — manual inputs (creates an actual campaign — always PAUSED, zero spend)</label>
    <div class="row">
      <div><label>Business name</label><input type="text" id="metaBizName" value="Test Business"/></div>
      <div><label>Budget (₦, total)</label><input type="number" id="metaBudget" value="15000"/></div>
    </div>
    <div class="row">
      <div><label>Days</label><input type="number" id="metaDays" value="7"/></div>
      <div><label>Image URL (must be a real, public direct-image link)</label><input type="text" id="metaImageUrl" value="https://images.unsplash.com/photo-1506744038136-46273834b3fb?w=1200&amp;h=628&amp;fit=crop&amp;fm=jpg"/></div>
    </div>
    <div class="row">
      <div><label>Headline</label><input type="text" id="metaHeadline" value="Chat With Us"/></div>
      <div><label>Primary text</label><input type="text" id="metaPrimaryText" value="Chat with us on WhatsApp!"/></div>
    </div>
    <button type="button" onclick="launchRealMetaAd()" style="margin-top:10px;background:#C2185B">🔴 Launch real ad (paused)</button>
    <div id="metaTestResult" style="font-size:13px;margin-top:10px"></div>
  </div>

  <details class="tree-wrap">
    <summary>▸ How Jane decides — the logic</summary>
    <div class="tree">
      <div class="lane">
        <span class="tag">Layer 0 · the LLM (Jane) understands</span>
        <p class="quote">"I want people who already know my boutique to find me — they can't reach me on Google."</p>
        <div class="inputs">
          <span class="chip">goal: leads</span>
          <span class="chip">behaviour: search</span>
          <span class="chip">budget: ₦15,000</span>
          <span class="chip">creative: photos</span>
          <span class="chip">geo: Lekki</span>
        </div>
      </div>
      <div class="flow">↓<small>hands structured inputs to the rule engine</small></div>
      <div class="rail"><span>Deterministic decision tree</span></div>

      <div class="node"><div class="num">1</div><div class="body"><b>Goal leads.</b> The goal of THIS campaign drives everything — decided per campaign, never per business.</div></div>
      <div class="node"><div class="num">2</div><div class="body"><b>Behaviour.</b> Business type sets a default; the user's stated behaviour or the goal overrides it.
        <div class="branchset"><span class="branch">default (hint)</span><span class="branch">→ user override</span><span class="branch">→ goal implication</span></div></div></div>
      <div class="node"><div class="num">3</div><div class="body"><b>Behaviour → platforms.</b>
        <div class="branchset"><span class="branch"><b>search</b> → Google</span><span class="branch"><b>discover</b> → Meta / TikTok</span><span class="branch"><b>mixed</b> → Meta + Google</span></div></div></div>
      <div class="node"><div class="num">4</div><div class="body"><b>Creative gate.</b> No native video → TikTok removed. Google Search needs no creative.</div></div>
      <div class="node"><div class="num">5</div><div class="body"><b>Budget gate.</b>
        <div class="branchset"><span class="branch">below floor → <b>advise</b> (pool / top up)</span><span class="branch">small → <b>one</b> best fit</span><span class="branch">funds several → <b>run several</b></span></div></div></div>
      <div class="node"><div class="num">6</div><div class="body"><b>Geography.</b> Radius / city / pin — a targeting setting WITHIN the platform, not a reason to switch platforms.</div></div>
      <div class="node"><div class="num">7</div><div class="body"><b>Recommend + explain.</b> Name the platform(s) AND explain why, in plain language — always. Both caps (per-business + per-account) attached.</div></div>
    </div>
  </details>

  <div class="card">
    <label>💬 Tell Jane what you want — in plain English</label>
    <textarea id="msg" rows="2" style="width:100%;box-sizing:border-box;font-size:14px;padding:10px 12px;border:1.5px solid #C2185B55;border-radius:9px;resize:vertical;font-family:inherit;color:#111" placeholder="e.g. I run a small restaurant in Surulere, I want more lunch customers this week, I've got 10k"></textarea>
    <button onclick="talk()" style="margin-top:10px">Talk to Jane</button>
    <div style="text-align:center;font-size:12px;color:#aaa;margin:12px 0 2px">— or fill it in manually —</div>
    <div class="row">
      <div><label>Business name</label><input type="text" id="name" value="Ada's Closet"/></div>
      <div><label>Category (hint only)</label><input type="text" id="cat" value="fashion"/></div>
    </div>
    <div class="row">
      <div><label>Goal of this campaign</label>
        <select id="goal">
          <option value="messages">Messages (WhatsApp)</option>
          <option value="leads">Leads</option>
          <option value="bookings">Bookings</option>
          <option value="walk_ins">Walk-ins</option>
          <option value="awareness">Awareness</option>
          <option value="sales">Sales</option>
        </select></div>
      <div><label>Budget (₦)</label><input type="number" id="budget" value="10000"/></div>
    </div>
    <label>How do customers buy this? (override the hint)</label>
    <select id="beh">
      <option value="">— use the business-type default —</option>
      <option value="search">They SEARCH for it (Google)</option>
      <option value="discover">They DISCOVER it scrolling (Meta/TikTok)</option>
      <option value="mixed">Both</option>
    </select>
    <label>City / area — enables pin-and-pocket targeting (optional)</label>
    <input type="text" id="city" placeholder="e.g. Surulere, Lagos, Lekki"/>
    <label class="chk"><input type="checkbox" id="video"/> Has native video (enables TikTok)</label>
    <label class="chk"><input type="checkbox" id="newthing"/> Brand-new thing nobody searches for yet</label>
    <label class="chk"><input type="checkbox" id="demand"/> People already look for this</label>
    <div class="examples">
      <span class="ex" onclick="ex({name:'Mama Kitchen',cat:'restaurant',goal:'messages',budget:10000,city:'Surulere'})">Lunch spot · Surulere pins</span>
      <span class="ex" onclick="ex({name:'Prime Homes',cat:'luxury real estate',goal:'leads',budget:60000,city:'Lagos'})">Luxury realtor · wealth pockets</span>
      <span class="ex" onclick="ex({name:'Ada Closet',cat:'fashion',goal:'leads',budget:15000,beh:'search'})">Fashion · they SEARCH my name</span>
      <span class="ex" onclick="ex({name:'Okafor Clinic',cat:'clinic',goal:'awareness',budget:10000,newthing:true})">Clinic · new-service launch</span>
      <span class="ex" onclick="ex({name:'GlowUp',cat:'skincare',goal:'awareness',budget:60000,video:true,city:'Lekki'})">Skincare ₦60k +video</span>
      <span class="ex" onclick="ex({name:'Tiny Shop',cat:'fashion',goal:'messages',budget:2000})">Tiny ₦2k</span>
    </div>
    <button onclick="run()">Ask Jane</button>
  </div>

  <div class="card out" id="out"></div>
</div>
<script>
async function talk(){
  const msg=document.getElementById('msg').value;
  const out=document.getElementById('out');out.style.display='block';
  const esc=t=>String(t||'').replace(/</g,'&lt;');
  out.innerHTML='<p class="thinking">🧠 Jane is reading your message…</p>';
  let d;
  try{
    const r=await fetch('/jane-ads/understand',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({message:msg})});
    if(!r.ok) throw new Error('HTTP '+r.status);
    d=await r.json();
  }catch(e){
    out.innerHTML='<p class="verdict advise">Couldn\\'t reach Jane</p><p class="why">The server was busy reloading. Try again.</p>';return;
  }
  const u=d.understood||{};
  // Fill the form from what Jane understood — visible proof she parsed the sentence.
  if(u.business_name) document.getElementById('name').value=u.business_name;
  if(u.category) document.getElementById('cat').value=u.category;
  if(u.goal) document.getElementById('goal').value=u.goal;
  if(u.budget_ngn) document.getElementById('budget').value=u.budget_ngn;
  document.getElementById('beh').value=u.stated_behaviour||'';
  if(u.city) document.getElementById('city').value=u.city;
  document.getElementById('video').checked=!!u.has_video;
  document.getElementById('newthing').checked=!!u.is_new_thing;
  document.getElementById('demand').checked=!!u.has_existing_demand;
  const chips='<div class="branchset" style="margin:6px 0 0">'+
    (u.category?'<span class="chip">'+esc(u.category)+'</span>':'')+
    (u.goal?'<span class="chip">goal: '+esc(u.goal)+'</span>':'')+
    (u.budget_ngn?'<span class="chip">₦'+Number(u.budget_ngn).toLocaleString()+'</span>':'')+
    (u.city?'<span class="chip">📍 '+esc(u.city)+'</span>':'')+
    (u.stated_behaviour?'<span class="chip">'+esc(u.stated_behaviour)+'</span>':'')+'</div>';
  if(d.decision==='need_more'){
    out.innerHTML='<p class="thinking">🧠 Here\\'s what I understood</p>'+chips+
      '<hr class="divider"/><p class="verdict advise">'+esc(d.question)+'</p>'+
      '<p class="why">Add it above (or in the message) and I\\'ll plan it.</p>';
    return;
  }
  // Understood everything → render the full plan (reuses the form path).
  run();
}
function ex(o){
  document.getElementById('name').value=o.name||'';
  document.getElementById('cat').value=o.cat||'';
  document.getElementById('goal').value=o.goal||'messages';
  document.getElementById('budget').value=o.budget||10000;
  document.getElementById('beh').value=o.beh||'';
  document.getElementById('city').value=o.city||'';
  document.getElementById('video').checked=!!o.video;
  document.getElementById('newthing').checked=!!o.newthing;
  document.getElementById('demand').checked=!!o.demand;
  run();
}
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
async function run(overridePlatforms, overrideReason){
  const beh=document.getElementById('beh').value;
  const body={business_name:document.getElementById('name').value,category:document.getElementById('cat').value,
    goal:document.getElementById('goal').value,
    budget_ngn:parseFloat(document.getElementById('budget').value||'0'),
    has_video:document.getElementById('video').checked,
    is_new_thing:document.getElementById('newthing').checked,
    has_existing_demand:document.getElementById('demand').checked,
    city:document.getElementById('city').value,
    stated_behaviour:beh||null};
  if(overridePlatforms && overridePlatforms.length){
    body.override_platforms=overridePlatforms; body.override_reason=overrideReason||'';
  }
  const out=document.getElementById('out');out.style.display='block';
  const naira=n=>'₦'+Number(n).toLocaleString();
  const esc=t=>String(t).replace(/</g,'&lt;');
  // 1. Reveal Jane's reasoning steps one at a time.
  out.innerHTML='<p class="thinking">🧠 Jane is working it out…</p><ul class="steps" id="steps"></ul>';
  let d;
  try{
    const r=await fetch('/jane-ads/plan',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    if(!r.ok) throw new Error('HTTP '+r.status);
    d=await r.json();
    if(!d || !d.decision) throw new Error('unexpected response');
  }catch(err){
    out.innerHTML='<p class="verdict advise">Couldn\\'t reach Jane</p>'+
      '<p class="why">The server was busy reloading for a second. Just click Ask Jane again.</p>';
    return;
  }
  const ul=document.getElementById('steps');
  for(const step of (d.trace||[])){
    const li=document.createElement('li');li.innerHTML=esc(step);ul.appendChild(li);
    await sleep(60);li.classList.add('show');await sleep(480);
  }
  document.querySelector('.thinking').textContent='🧠 How Jane decided';
  await sleep(250);
  // 2. Then reveal the verdict below the reasoning.
  if(d.decision==='advise'){
    out.insertAdjacentHTML('beforeend','<hr class="divider"/>'+
      '<p class="verdict advise">Jane advises: don\\'t run yet</p>'+
      '<p class="why">'+d.advice.reason+'</p>'+
      (d.advice.can_pool?'<p class="ok">✓ Can pool with similar businesses to clear the floor.</p>':''));
    return;
  }
  let html='<hr class="divider"/>'+
    (d.overridden?'<p class="pill" style="background:#C2185B22;color:#C2185B;display:inline-block;margin-bottom:8px">↺ overridden — Jane recommended '+(d.jane_recommended_platforms||[]).map(p=>p.toUpperCase()).join(' + ')+'</p>':'')+
    '<p class="verdict">'+d.platforms.map(p=>p.platform.toUpperCase()).join(' + ')+'</p>'+
    '<span class="pill">goal: '+d.goal+'</span> <span class="pill">'+d.behaviour+'</span> '+
    '<span class="pill">cap '+naira(d.per_business_cap_ngn)+'</span>'+
    '<p class="why">"'+d.explanation+'"</p>';
  d.platforms.forEach(p=>{html+='<div class="plat"><b>'+p.platform.toUpperCase()+'</b>'+
    '<span class="meta">'+naira(p.budget_ngn)+' · '+p.days+' days · '+p.variants+' variant(s) · test: '+p.test_scope+'</span></div>';});
  html+='<div style="margin-top:14px;padding:12px 14px;background:#f6f5f3;border-radius:10px">'+
    '<div style="font-size:12px;font-weight:700;color:#555;margin-bottom:8px">Not what you expected? Override Jane\\'s platform choice:</div>'+
    '<div class="branchset" id="ovrPlats">'+
      ['meta','google','tiktok'].map(p=>'<label class="chip" style="cursor:pointer"><input type="checkbox" value="'+p+'" style="margin-right:4px"/>'+p.toUpperCase()+'</label>').join('')+
    '</div>'+
    '<input type="text" id="ovrReason" placeholder="why? (optional)" style="margin-top:8px;width:100%;box-sizing:border-box;padding:8px 10px;border:1.5px solid #e0dcd9;border-radius:8px;font-size:13px"/>'+
    '<button type="button" onclick="runOverride()" style="background:#555;margin-top:8px;padding:9px 14px;width:auto">↺ Run with my choice instead</button>'+
  '</div>';
  if(d.geo){
    const g=d.geo;
    html+='<p class="thinking" style="margin-top:18px">📍 Geo — '+(g.mode==='watering_hole'?'watering-hole (go to where they gather)':'own-radius (pull them in)')+'</p>';
    if(g.pins && g.pins.length){
      g.pins.forEach(pin=>{html+='<div class="plat"><b>'+esc(pin.name)+'</b>'+
        '<span class="meta">~'+pin.radius_km+'km · '+esc(pin.reason||'')+'</span></div>';});
      html+='<p class="why">"'+esc(g.explanation)+'"</p>';
    } else {
      html+='<p class="why">"'+esc(g.explanation)+'"</p>';
    }
  }
  const s=d.simulation;
  const priceLabel = s.price_min_ngn===s.price_max_ngn
    ? naira(s.price_max_ngn)
    : naira(s.price_min_ngn)+'→'+naira(s.price_max_ngn)+' (dynamic)';
  const convLabel = s.prepaid_stopped
    ? s.conversations_charged+' of '+s.conversations_delivered+' (prepaid cap hit)'
    : s.conversations_charged;
  html+='<p class="thinking" style="margin-top:18px">💳 Real wallet — top up, charge, prepaid-first</p>'+
    '<div class="sim">'+
    '<div class="kpi"><div class="n">'+convLabel+'</div><div class="l">Conversations charged</div></div>'+
    '<div class="kpi"><div class="n">'+priceLabel+'</div><div class="l">Price / conversation</div></div>'+
    '<div class="kpi"><div class="n">'+naira(s.wallet_before_ngn)+' → '+naira(s.wallet_after_ngn)+'</div><div class="l">Wallet balance</div></div>'+
    '<div class="kpi"><div class="n '+(s.cap_respected?'ok':'')+'">'+(s.cap_respected?'✓ within cap':'✗ over cap')+'</div><div class="l">Spend ('+naira(s.spent_ngn)+')</div></div>'+
    '</div>';
  const loggedIn=!!authToken;
  html+='<div style="margin-top:16px">'+
    '<div class="branchset" style="margin-bottom:8px">'+
      '<button type="button" onclick="genCreative(\\'generate\\')" style="background:#111;width:auto;margin:0;padding:10px 16px">🎨 Generate'+(loggedIn?' (my brand)':'')+'</button>'+
      '<button type="button" onclick="triggerUpload()" style="background:'+(loggedIn?'#555':'#ccc')+';width:auto;margin:0;padding:10px 16px" '+(loggedIn?'':'disabled title="log in first"')+'>📤 Upload my own photo/video</button>'+
      '<button type="button" onclick="pickDraft()" style="background:'+(loggedIn?'#555':'#ccc')+';width:auto;margin:0;padding:10px 16px" '+(loggedIn?'':'disabled title="log in first"')+'>🗂️ Pick from my drafts</button>'+
    '</div>'+
    '<input type="file" id="uploadFile" accept="image/png,image/jpeg,image/webp,video/mp4,video/quicktime,video/webm" style="display:none" onchange="uploadAndGenerate()"/>'+
  '</div><div id="creative"></div>';
  out.insertAdjacentHTML('beforeend',html);
}
function runOverride(){
  const checked=[...document.querySelectorAll('#ovrPlats input:checked')].map(c=>c.value);
  if(!checked.length){ alert('Pick at least one platform to override with.'); return; }
  run(checked, document.getElementById('ovrReason').value);
}
async function viewLog(){
  if(!authToken){ alert('Log in first to view the decision log.'); return; }
  const panel=document.getElementById('logPanel');
  const esc=t=>String(t||'').replace(/</g,'&lt;');
  panel.innerHTML='<p class="thinking" style="margin-top:10px">📋 Loading…</p>';
  let d;
  try{
    const r=await fetch('/jane-ads/instrumentation/demo',{headers:{'Authorization':'Bearer '+authToken}});
    d=await r.json();
    if(!r.ok) throw new Error(d.detail||('HTTP '+r.status));
  }catch(e){ panel.innerHTML='<p class="why">Could not load the log: '+esc(e.message||e)+'</p>'; return; }
  let h='<hr class="divider"/><p class="thinking">📋 Decisions ('+d.decisions.length+')</p>';
  if(!d.decisions.length) h+='<p class="why">No decisions logged yet — run a plan above.</p>';
  d.decisions.forEach(dec=>{
    const plats=(dec.overridden?dec.final_platforms:dec.jane_platforms).map(p=>p.toUpperCase()).join(' + ')||'—';
    h+='<div class="plat"><b>'+dec.decision.toUpperCase()+(dec.overridden?' <span class="pill" style="background:#C2185B22;color:#C2185B">overridden</span>':'')+'</b>'+
      '<span class="meta">'+esc(plats)+' · '+new Date(dec.at).toLocaleString()+'</span></div>';
  });
  if(d.overrides.length){
    h+='<p class="thinking" style="margin-top:14px">↺ Overrides ('+d.overrides.length+')</p>';
    d.overrides.forEach(o=>{
      h+='<div class="plat"><b>'+o.jane_platforms.map(p=>p.toUpperCase()).join(' + ')+' → '+o.user_platforms.map(p=>p.toUpperCase()).join(' + ')+'</b>'+
        '<span class="meta">'+esc(o.reason||'no reason given')+'</span></div>';
    });
  }
  panel.innerHTML=h;
}

async function launchRealMetaAd(){
  if(!authToken){ alert('Log in first to launch a real Meta ad.'); return; }
  const box=document.getElementById('metaTestResult');
  const esc=t=>String(t||'').replace(/</g,'&lt;');
  box.innerHTML='<p class="thinking">🔴 Creating a real (paused) campaign on Meta…</p>';
  const body={
    business_name: document.getElementById('metaBizName').value,
    budget_ngn: parseFloat(document.getElementById('metaBudget').value||'0'),
    days: parseInt(document.getElementById('metaDays').value||'7', 10),
    image_url: document.getElementById('metaImageUrl').value,
    headline: document.getElementById('metaHeadline').value,
    primary_text: document.getElementById('metaPrimaryText').value,
  };
  let d;
  try{
    const r=await fetch('/jane-ads/meta/test-launch',{method:'POST',
      headers:{'Content-Type':'application/json','Authorization':'Bearer '+authToken},
      body:JSON.stringify(body)});
    d=await r.json();
    if(!r.ok) throw new Error(d.detail||('HTTP '+r.status));
  }catch(e){ box.innerHTML='<p class="why">Launch failed: '+esc(e.message||e)+'</p>'; return; }
  box.innerHTML='<div class="plat"><b>✅ Real campaign created</b>'+
    '<span class="meta">campaign_id: '+esc(d.campaign_id)+'</span></div>'+
    '<p class="why">'+esc(d.note)+'</p>'+
    '<a href="'+d.ads_manager_url+'" target="_blank" rel="noopener">Open in Ads Manager →</a>';
}

async function launchFromMessage(){
  if(!authToken){ alert('Log in first (top card) to run the full flow.'); return; }
  const box=document.getElementById('osResult');
  const esc=t=>String(t||'').replace(/</g,'&lt;');
  const naira=n=>'₦'+Number(n).toLocaleString();
  box.innerHTML='<p class="thinking">🧠 Jane is reading your message → deciding the platform → writing copy → generating a real AI image → pushing to Meta.<br/>This takes ~60–90s (the AI image is the slow part). Hang tight…</p>';
  const body={
    message: document.getElementById('osMsg').value,
    business_name: document.getElementById('osBizName').value,
    category: document.getElementById('osCategory').value,
  };
  let d;
  try{
    const r=await fetch('/jane-ads/meta/launch-from-message',{method:'POST',
      headers:{'Content-Type':'application/json','Authorization':'Bearer '+authToken},
      body:JSON.stringify(body)});
    d=await r.json();
    if(!r.ok) throw new Error(d.detail||('HTTP '+r.status));
  }catch(e){ box.innerHTML='<p class="why">Failed: '+esc(e.message||e)+'</p>'; return; }

  if(d.stage==='need_more'){
    box.innerHTML='<p class="verdict advise">'+esc(d.question)+'</p><p class="why">Add it to the message and try again.</p>';
    return;
  }
  if(d.stage==='advise'){
    box.innerHTML='<p class="verdict advise">Jane advises: don\\'t run yet</p><p class="why">'+esc(d.advice.reason)+'</p>';
    return;
  }
  const u=d.understood||{}, pl=d.plan||{}, cr=d.creative||{}, la=d.launch||{};
  let h='<hr class="divider"/>';
  // 1. What Jane understood
  h+='<p class="thinking">🧠 What Jane understood</p><div class="branchset">'+
    (u.business_name?'<span class="chip">'+esc(u.business_name)+'</span>':'')+
    (u.category?'<span class="chip">'+esc(u.category)+'</span>':'')+
    (u.goal?'<span class="chip">goal: '+esc(u.goal)+'</span>':'')+
    (u.budget_ngn?'<span class="chip">'+naira(u.budget_ngn)+'</span>':'')+
    (u.city?'<span class="chip">📍 '+esc(u.city)+'</span>':'')+'</div>';
  // 2. Jane's decision
  h+='<p class="thinking" style="margin-top:14px">🎯 Jane\\'s plan</p>';
  if(d.forced_to_meta) h+='<p class="pill" style="background:#C2185B22;color:#C2185B;display:inline-block">Jane leaned '+(d.jane_recommended_platforms||[]).join(' + ').toUpperCase()+' — forced to META (only live adapter for now)</p>';
  h+='<p class="why">"'+esc(pl.explanation)+'"</p>';
  (pl.platforms||[]).forEach(p=>{h+='<div class="plat"><b>'+p.platform.toUpperCase()+'</b><span class="meta">'+naira(p.budget_ngn)+' · '+p.days+' days · '+p.variants+' variant(s) · test: '+p.test_scope+'</span></div>';});
  if(pl.geo && pl.geo.pins && pl.geo.pins.length){
    h+='<p class="why" style="margin-top:6px">📍 Targeting: '+pl.geo.pins.map(x=>esc(x.name)).join(', ')+'</p>';
  }
  // 3. The generated creative
  h+='<p class="thinking" style="margin-top:14px">🎨 The ad Jane made</p>';
  if(cr.image_url){ h+='<img src="'+cr.image_url+'" alt="ad" style="width:100%;max-width:260px;border-radius:12px;display:block;margin:8px 0"/>'; }
  h+='<p class="verdict" style="font-size:16px">'+esc(cr.headline)+'</p>'+
     '<p class="why">"'+esc(cr.primary_text)+'"</p>'+
     '<div class="plat"><b>Call to action</b><span class="meta">'+esc(cr.cta)+'</span></div>';
  // 4. The live campaign
  h+='<hr class="divider"/><div class="plat"><b>✅ Pushed to Meta (PAUSED)</b><span class="meta">campaign '+esc(la.campaign_id)+'</span></div>'+
     '<p class="why">'+esc(la.note)+'</p>'+
     '<a href="'+la.ads_manager_url+'" target="_blank" rel="noopener" style="font-weight:800;color:#C2185B">Open in Ads Manager →</a>';
  box.innerHTML=h;
}

// ── Auth (needed for brand-playbook / upload / draft sources) ────────────────
let authToken = localStorage.getItem('janeAdsToken') || '';
let authEmail = localStorage.getItem('janeAdsEmail') || '';
function updateAuthStatus(){
  document.getElementById('authStatus').textContent = authToken ? ('✓ Logged in as '+authEmail) : '';
  document.getElementById('authEmail').style.display = authToken ? 'none' : '';
  document.getElementById('authPassword').style.display = authToken ? 'none' : '';
}
updateAuthStatus();
async function doLogin(){
  const email=document.getElementById('authEmail').value;
  const password=document.getElementById('authPassword').value;
  const status=document.getElementById('authStatus');
  status.textContent='Logging in…';
  try{
    const r=await fetch('/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({email,password})});
    const d=await r.json();
    const token=d.responseData && d.responseData.accessToken;
    if(!token) throw new Error(d.responseMessage||'login failed');
    authToken=token; authEmail=email;
    localStorage.setItem('janeAdsToken',token); localStorage.setItem('janeAdsEmail',email);
    updateAuthStatus();
  }catch(e){ status.textContent='Login failed — check your credentials.'; }
}

// ── Ad creative — anonymous (generate only) vs authenticated (all 3 sources) ─
function renderCreative(a){
  const esc=t=>String(t||'').replace(/</g,'&lt;');
  const box=document.getElementById('creative');
  let h='<hr class="divider"/>';
  if(a.source) h+='<span class="pill">source: '+esc(a.source)+'</span>';
  if(a.image_url && a.is_video){
    h+='<video src="'+a.image_url+'" controls style="width:100%;max-width:280px;border-radius:12px;display:block;margin:10px auto"></video>';
  } else if(a.image_url){
    h+='<img src="'+a.image_url+'" alt="ad" style="width:100%;max-width:280px;border-radius:12px;display:block;margin:10px auto"/>';
  } else {
    h+='<p class="why">(Media unavailable — showing copy only.)</p>';
  }
  h+='<p class="verdict" style="font-size:16px">'+esc(a.headline)+'</p>'+
     '<p class="why">"'+esc(a.primary_text)+'"</p>'+
     '<div class="plat"><b>Call to action</b><span class="meta">'+esc(a.cta)+'</span></div>';
  box.innerHTML=h;
}
async function genCreative(source, extra){
  extra = extra || {};
  const box=document.getElementById('creative');
  box.innerHTML='<p class="thinking" style="margin-top:14px">🎨 Jane is making the ad…</p>';
  const base={business_name:document.getElementById('name').value,category:document.getElementById('cat').value,
    goal:document.getElementById('goal').value,description:'',city:document.getElementById('city').value};
  let url='/jane-ads/creative', headers={'Content-Type':'application/json'}, body=base;
  if(authToken){
    url='/jane-ads/creative/for-brand';
    headers['Authorization']='Bearer '+authToken;
    body={...base, source, ...extra};
  }
  let a;
  try{
    const r=await fetch(url,{method:'POST',headers,body:JSON.stringify(body)});
    a=await r.json();
    if(!r.ok) throw new Error(a.detail||('HTTP '+r.status));
  }catch(e){ box.innerHTML='<p class="why">Couldn\\'t generate the creative: '+String(e.message||e)+'</p>'; return; }
  renderCreative(a);
}
function triggerUpload(){
  if(!authToken){ alert('Log in first to upload your own photo.'); return; }
  document.getElementById('uploadFile').click();
}
async function uploadAndGenerate(){
  const input=document.getElementById('uploadFile');
  const file=input.files[0];
  if(!file) return;
  const box=document.getElementById('creative');
  const isVid=file.type.startsWith('video/');
  box.innerHTML='<p class="thinking" style="margin-top:14px">📤 Uploading your '+(isVid?'video':'photo')+'…</p>';
  const form=new FormData(); form.append('file',file);
  try{
    const r=await fetch('/jane-ads/creative/upload',{method:'POST',headers:{'Authorization':'Bearer '+authToken},body:form});
    const d=await r.json();
    if(!r.ok) throw new Error(d.detail||'upload failed');
    await genCreative('upload',{reference_image_url:d.url,is_video:d.is_video});
  }catch(e){ box.innerHTML='<p class="why">Upload failed: '+String(e.message||e)+'</p>'; }
}
async function pickDraft(){
  if(!authToken){ alert('Log in first to pick from your drafts.'); return; }
  const box=document.getElementById('creative');
  box.innerHTML='<p class="thinking" style="margin-top:14px">🗂️ Loading your drafts…</p>';
  try{
    const r=await fetch('/jane-ads/creative/drafts',{headers:{'Authorization':'Bearer '+authToken}});
    const d=await r.json();
    const drafts=d.drafts||[];
    if(!drafts.length){ box.innerHTML='<p class="why">No drafts with images found yet.</p>'; return; }
    let h='<p class="thinking" style="margin-top:14px">🗂️ Pick a draft</p><div class="branchset">';
    drafts.forEach(dr=>{
      h+='<img src="'+dr.image_url+'" alt="draft" style="width:64px;height:96px;object-fit:cover;border-radius:6px;cursor:pointer;border:2px solid transparent" '+
         'onclick="genCreative(\\'draft\\',{draft_id:\\''+dr.draft_id+'\\'})"/>';
    });
    h+='</div>';
    box.innerHTML=h;
  }catch(e){ box.innerHTML='<p class="why">Could not load drafts.</p>'; }
}
</script>
</body></html>"""


# ── Corpus upload (standalone admin page) ────────────────────────────────────
# A page of its own rather than a screen inside the app: the people who maintain
# the strategy workbook are not the people using Jane, and the seeding workflow is
# "export the sheet, drop it here" — nothing else in the product.

@router.post("/corpus/upload")
async def corpus_upload(
    file: UploadFile = File(...),
    dry_run: bool = Query(False, description="Validate without writing"),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
) -> dict:
    """Ingest an uploaded strategy workbook.

    Idempotent: the import upserts on (strategy_id, version), so re-uploading the
    same sheet updates in place and never duplicates. It also cannot approve —
    IngestionCannotApprove fires on any row marked Approved — so a sheet edit can
    add and revise records but never push one live on its own.
    """
    import os
    import tempfile

    from app.core.config import settings

    from .corpus import import_rows, read_records_sheet
    from .store import InMemoryStrategyStore, MongoStrategyStore

    # Same allowlist as the billing report, but its wording ("not authorized for the
    # billing report") makes no sense here — say what actually happened.
    if not (settings.JANE_ADS_ADMIN_EMAILS or "").strip():
        raise HTTPException(status_code=503, detail="Corpus upload is not configured.")
    if not _is_ads_admin(token):
        raise HTTPException(
            status_code=403,
            detail="That account can't upload the corpus. Ask for it to be added to the "
                   "corpus admin list.",
        )

    name = (file.filename or "").lower()
    if not name.endswith((".xlsx", ".xlsm")):
        raise HTTPException(status_code=400, detail="Upload the .xlsx workbook itself.")

    payload = await file.read()
    if not payload:
        raise HTTPException(status_code=400, detail="That file is empty.")

    tmp_path = ""
    try:
        fd, tmp_path = tempfile.mkstemp(suffix=".xlsx")
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
        try:
            rows = read_records_sheet(tmp_path)
        except Exception as e:                       # noqa: BLE001 — a bad sheet is a 400
            print(f"[JaneAds] workbook unreadable: {e}", flush=True)
            raise HTTPException(status_code=400, detail="We couldn't read that file. Upload the Excel "
                                                        "workbook (.xlsx) exactly as it was exported, then try again.")

        store = MongoStrategyStore(db)
        if not dry_run:
            await store.ensure_indexes()
        report = await import_rows(rows, store if not dry_run else InMemoryStrategyStore())
        return {
            "status": True,
            "responseMessage": report.summary(),
            "responseData": {
                "dry_run": dry_run,
                "rows_read": report.total_seen,
                "imported": report.imported,
                "skipped_examples": report.skipped_examples,
                "rejected": [
                    {"row": e.row, "strategy_id": e.strategy_id, "reason": e.reason}
                    for e in report.errors
                ],
                "corpus_size": (await store.count()) if not dry_run else None,
            },
        }
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)


@router.get("/corpus/upload", response_class=HTMLResponse, include_in_schema=False)
async def corpus_upload_page() -> str:
    """The page itself. Self-contained — no build step, no bundle, nothing to deploy
    beyond this file. Auth is the caller's own token, pasted once and kept in
    localStorage, because this sits outside the app's session."""
    return _CORPUS_UPLOAD_HTML


_CORPUS_UPLOAD_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Ad Strategy Corpus — Upload</title>
<style>
  :root { --ink:#1a0a12; --pink:#C2185B; --line:#e6e2df; --muted:#7a7a7a; --bg:#faf8f7; }
  * { box-sizing:border-box }
  body { margin:0; padding:32px 20px; background:var(--bg); color:var(--ink);
         font:15px/1.6 Urbanist,-apple-system,Segoe UI,Roboto,sans-serif }
  main { max-width:640px; margin:0 auto }
  h1 { font-size:22px; font-weight:800; margin:0 0 4px }
  p.sub { color:var(--muted); margin:0 0 28px }
  .card { background:#fff; border:1px solid var(--line); border-radius:14px; padding:22px; margin-bottom:16px }
  label { display:block; font-weight:700; font-size:13px; margin-bottom:6px }
  input[type=password], input[type=file] { width:100%; padding:10px 12px; border:1px solid var(--line);
         border-radius:9px; font:inherit; background:#fff }
  .row { margin-bottom:16px }
  .check { display:flex; align-items:center; gap:8px; font-size:14px; color:var(--muted) }
  button { width:100%; padding:12px; border:none; border-radius:10px; background:var(--pink);
           color:#fff; font:inherit; font-weight:700; cursor:pointer }
  button:disabled { background:#d9c3cd; cursor:default }
  .out { display:none; margin-top:16px; padding:16px; border-radius:10px; font-size:14px }
  .ok { background:#eaf7ee; border:1px solid #bfe3c9 }
  .bad { background:#fdecea; border:1px solid #f5c4bf }
  .stat { display:flex; gap:22px; margin:10px 0 4px; flex-wrap:wrap }
  .stat b { display:block; font-size:19px }
  .stat span { color:var(--muted); font-size:12px }
  table { width:100%; border-collapse:collapse; margin-top:10px; font-size:13px }
  td, th { text-align:left; padding:5px 6px; border-bottom:1px solid var(--line); vertical-align:top }
  .note { color:var(--muted); font-size:12.5px; line-height:1.6 }
</style></head><body><main>
  <h1>Ad Strategy Corpus</h1>
  <p class="sub">Sign in, choose the workbook, upload. Records are added and updated;
     nothing goes live on its own.</p>

  <div class="card">
    <div class="row">
      <label for="em">Email</label>
      <input id="em" type="email" placeholder="you@urisocial.com" autocomplete="username">
    </div>
    <div class="row">
      <label for="pw">Password</label>
      <input id="pw" type="password" placeholder="Your URI Social password"
             autocomplete="current-password">
    </div>
    <div class="row">
      <label for="f">Workbook (.xlsx)</label>
      <input id="f" type="file" accept=".xlsx,.xlsm">
    </div>
    <div class="row check">
      <input id="dry" type="checkbox" checked>
      <label for="dry" style="margin:0;font-weight:400">Dry run — check it first, write nothing</label>
    </div>
    <button id="go">Upload</button>
    <div id="out" class="out"></div>
  </div>

  <p class="note">
    Re-uploading the same sheet is safe — records match on ID and version, so they update
    in place rather than duplicating. Rows marked <b>Approved</b> in the sheet are refused:
    approval is a separate human step, and an upload can never push a record live.
    <b>EXAMPLE</b> rows are skipped. Any row missing a mandatory field is rejected and
    listed below with its row number, so it can be fixed in the sheet.
  </p>

<script>
const $ = id => document.getElementById(id);
// Email is remembered so it need only be typed once. The password never is.
$("em").value = localStorage.getItem("corpus_email") || "";

async function signIn(email, password) {
  const r = await fetch("/auth/login", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email, password }),
  });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.detail || "That email and password did not work.");
  const rd = j.responseData || {};
  const tok = (rd.tokens || {}).accessToken || rd.accessToken;
  if (!tok) throw new Error("Signed in, but no access token came back.");
  return tok;
}

$("go").onclick = async () => {
  const email = $("em").value.trim(), pw = $("pw").value, file = $("f").files[0], out = $("out");
  out.style.display = "block";
  if (!email || !pw) { out.className = "out bad"; out.textContent = "Email and password are both needed."; return; }
  if (!file) { out.className = "out bad"; out.textContent = "Choose the workbook file first."; return; }
  localStorage.setItem("corpus_email", email);

  $("go").disabled = true; $("go").textContent = "Working\u2026";
  out.className = "out"; out.textContent = "Signing in\u2026";
  try {
    const tok = await signIn(email, pw);
    out.textContent = "Reading the workbook\u2026";
    const fd = new FormData(); fd.append("file", file);
    const r = await fetch("/jane-ads/corpus/upload?dry_run=" + $("dry").checked,
                          { method:"POST", headers:{ Authorization:"Bearer " + tok }, body: fd });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) {
      out.className = "out bad";
      out.textContent = j.detail || ("Upload failed (" + r.status + ")");
      return;
    }
    const d = j.responseData || {};
    out.className = "out ok";
    out.innerHTML =
      "<b>" + (d.dry_run ? "Dry run \u2014 nothing written" : "Imported") + "</b>" +
      '<div class="stat">' +
        "<div><b>" + d.rows_read + "</b><span>rows read</span></div>" +
        "<div><b>" + d.imported + "</b><span>imported</span></div>" +
        "<div><b>" + d.skipped_examples + "</b><span>examples skipped</span></div>" +
        "<div><b>" + (d.rejected || []).length + "</b><span>rejected</span></div>" +
        (d.corpus_size != null ? "<div><b>" + d.corpus_size + "</b><span>in corpus</span></div>" : "") +
      "</div>" +
      ((d.rejected || []).length
        ? "<table><tr><th>Row</th><th>ID</th><th>Why it was rejected</th></tr>" +
          d.rejected.map(e => "<tr><td>" + e.row + "</td><td>" + e.strategy_id +
                              "</td><td>" + e.reason + "</td></tr>").join("") + "</table>"
        : "");
  } catch (e) {
    out.className = "out bad"; out.textContent = "Could not reach the server: " + e.message;
  } finally {
    $("go").disabled = false; $("go").textContent = "Upload";
  }
};
</script></main></body></html>"""


@router.post("/admin/seed-vsg01-corpus", include_in_schema=False)
async def _admin_seed_vsg01_corpus(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
) -> dict:
    """ONE-OFF PRODUCTION BOOTSTRAP — mirrors migrations/seed_and_approve_vsg01_corpus.py
    exactly, but runs inside the deployed app (using the same get_db_dependency every
    real request uses) instead of needing direct network access to the DocumentDB
    cluster, which is VPC-private and unreachable from outside. Idempotent — safe to
    call more than once: records already ingested are left alone, and only records
    not yet approved get approved.

    Gated by _require_ads_admin — a real authenticated caller whose own JWT email is
    on JANE_ADS_ADMIN_EMAILS, the same allowlist the billing report above already
    uses — not a shared static secret. approved_by is the caller's own verified
    email (corpus.py's own rule: ingestion can never self-approve; this way it can
    never be spoofed to a placeholder). Remove this endpoint once the corpus is
    confirmed seeded and approved in prod."""
    _require_ads_admin(token)
    approved_by = ((token.get("claims", {}) or {}).get("email") or "").lower()

    from .entities import StrategyStatus
    from .store import MongoStrategyStore
    from .vsg01_corpus_seed import build_vsg01_strategies

    store = MongoStrategyStore(db)
    await store.ensure_indexes()

    strategies = build_vsg01_strategies()
    to_ingest, to_approve, already_approved = [], [], []
    for s in strategies:
        existing = await store.get(s.strategy_id, s.version)
        if existing is None:
            to_ingest.append(s)
            to_approve.append(s)
        elif existing.status is StrategyStatus.APPROVED:
            already_approved.append(s.strategy_id)
        else:
            to_approve.append(s)

    for s in to_ingest:
        await store.ingest(s)
    for s in to_approve:
        await store.approve(s.strategy_id, s.version, approved_by=approved_by)

    approved = await store.fetch_approved()
    vsg01_ids = {s.strategy_id for s in strategies}
    live = sorted(r.strategy_id for r in approved if r.strategy_id in vsg01_ids)

    return {
        "success": True,
        "approved_by": approved_by,
        "newly_ingested": [s.strategy_id for s in to_ingest],
        "newly_approved": [s.strategy_id for s in to_approve],
        "already_approved_before_this_call": already_approved,
        "total_live_now": len(live),
        "total_expected": len(strategies),
        "live_strategy_ids": live,
    }
