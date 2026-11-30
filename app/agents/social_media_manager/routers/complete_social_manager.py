# app/agents/social_media_manager/routers/complete_social_manager.py

import asyncio
import json
import re
import subprocess
import traceback
from fastapi import APIRouter, Body, Depends, Header, HTTPException, BackgroundTasks, Query, Request, Response, UploadFile, File, Form
from fastapi.responses import RedirectResponse, StreamingResponse, JSONResponse
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel, Field
from typing import List, Optional, Dict, Any, AsyncGenerator
from datetime import datetime
from bson import ObjectId

from app.dependencies import get_db_dependency, get_active_brand_context, flexible_auth, get_flexible_brand_context
from app.core.auth_bearer import JWTBearer
from app.middleware.api_key_auth import verify_api_key
from app.models.api_key import APIKey
from app.core.config import settings
from app.domain.responses.uri_response import UriResponse

from ..services.content_generation_service import ContentGenerationService
from ..services.image_content_service import ImageContentService
from ..services.social_account_service import SocialAccountService
from ..services.approval_workflow_service import ApprovalWorkflowService
from ..services.auto_content_service import AutoContentService
from ..services.brand_profile_service import BrandProfileService
from ..services.outstand_service import OutstandService
from ..services.meta_oauth import build_authorize_url as build_meta_authorize_url
from ..services.voice_sample_analyzer_service import VoiceSampleAnalyzerService

router = APIRouter(tags=["Social Media Manager"])


async def flexible_token(auth: dict = Depends(flexible_auth)) -> dict:
    """Accept a dashboard JWT OR an SDK API key (as prod does on every route here),
    returning the shape this router's code reads from a JWTBearer token: user_id at
    the top level plus the JWT's "claims". An API key has no JWT, so its claims
    carry just the userId."""
    claims = dict(((auth.get("jwt_payload") or {}).get("claims") or {}))
    claims.setdefault("userId", auth.get("user_id"))
    return {**auth, "claims": claims}

# Strong references to fire-and-forget background image-generation tasks, so they
# aren't garbage-collected mid-flight (asyncio only weakly tracks pending tasks).
# Entries remove themselves via add_done_callback once finished.
_BG_IMAGE_TASKS: set = set()


def _apply_intelligent_fallbacks(profile_data: Dict[str, Any], missing_fields: List[str]) -> Dict[str, Any]:
    """
    Apply intelligent, brand-safe fallbacks for missing brand profile fields.
    Uses URI Social's brand identity when user's brand is incomplete.

    This prevents hallucinations while maintaining good UX.
    """
    profile = profile_data.copy()

    # URI Social brand colors (sophisticated, professional palette)
    URI_BRAND_COLORS = [
        "#C41E3A",  # Deep magenta (primary)
        "#FFFEF2",  # Ivory white (secondary)
        "#8B1538",  # Darker magenta (accent)
        "#FFE5EC",  # Soft blush (light accent)
    ]

    if "brand_colors" in missing_fields:
        profile["brand_colors"] = URI_BRAND_COLORS
        print(f"🎨 Fallback: Using URI Social brand colors {URI_BRAND_COLORS}")

    if "brand_name" in missing_fields:
        # Use a generic but professional placeholder
        profile["brand_name"] = profile.get("business_name", "Your Brand")
        print(f"📛 Fallback: Using placeholder brand name: {profile['brand_name']}")

    if "industry" in missing_fields:
        # Default to general_other which uses lifestyle_natural style (no text overlays)
        profile["industry"] = "general_other"
        print(f"🏭 Fallback: Using general industry category")

    if "style_selections" not in profile or not profile.get("style_selections"):
        # Default to lifestyle_natural - clean, no text overlays, safe
        profile["style_selections"] = ["lifestyle_natural"]
        profile["style_prompt_fragments"] = []
        profile["style_rotation_index"] = 0
        print(f"🎨 Fallback: Using lifestyle_natural style (no text overlays)")

    if "region" not in profile or not profile.get("region"):
        # Default to West Africa since most users are likely Nigerian
        profile["region"] = "West Africa, Nigeria"
        print(f"🌍 Fallback: Using West Africa, Nigeria as default region")

    return profile


def video_draft_platform(target: str) -> str:
    """The network behind a video target: "instagram_reels" -> "instagram", "facebook_reels" -> "facebook"."""
    return target[: -len("_reels")] if target.endswith("_reels") else target



def _own_job(job, user_id, legacy_ok: bool = False):
    """The job if the caller owns it, else None (callers answer 404 either way, so a
    stranger can't tell a real job id from a made-up one). legacy_ok admits jobs created
    before owners were recorded on that job type; those carry no user_id."""
    if not job or not user_id:
        return None
    owner = job.get("user_id")
    if owner == user_id or (legacy_ok and owner is None):
        return job
    return None

def _get_user_id(token: dict) -> str | None:
    """
    Extract user_id from JWT payload.
    Supports common shapes:
      - {"user_id": "..."} or {"userId": "..."} or {"id": "..."} or {"sub": "..."}
      - {"claims": {"userId": "..."}} or {"claims": {"user_id": "..."}}
    """
    if not isinstance(token, dict):
        return None

    # 1) flat keys (top-level)
    for k in ("user_id", "userId", "id", "sub"):
        v = token.get(k)
        if v:
            return str(v)

    # 2) nested claims
    claims = token.get("claims") or {}
    if isinstance(claims, dict):
        for k in ("userId", "user_id", "id", "sub"):
            v = claims.get(k)
            if v:
                return str(v)

    return None


def _brand_scope(user_id: str, brand_id: Optional[str]) -> Dict[str, Any]:
    """
    Brand-aware Mongo filter for Jane data (drafts, performance, etc.).

    - Agency brand → filter strictly by brand_id, fully isolating that client.
    - Personal/solo brand → filter by user_id BUT exclude docs that belong to a
      different (agency) brand. Without this exclusion, agency brand drafts (which
      store both user_id and brand_id) leak into the personal brand view.
    """
    from app.models.brand_account import BrandAccount
    personal_bid = BrandAccount.personal_brand_id(user_id)
    if brand_id and brand_id != personal_bid:
        return {"brand_id": brand_id}
    # Personal brand: match by user_id, but only docs that are NOT stamped with
    # an agency brand_id (legacy docs have no brand_id; personal brand docs have
    # brand_id == personal_bid or brand_id not present).
    return {
        "user_id": user_id,
        "$or": [
            {"brand_id": {"$exists": False}},
            {"brand_id": None},
            {"brand_id": personal_bid},
        ],
    }


# Pydantic models for requests
class BrandContextRequest(BaseModel):
    brand_name: Optional[str] = None
    brand_colors: Optional[List[str]] = None
    brand_voice: Optional[str] = None
    target_audience: Optional[str] = None
    business_description: Optional[str] = None
    tagline: Optional[str] = None
    industry: Optional[str] = None
    key_products_services: Optional[List[str]] = None

class StoryboardRequest(BaseModel):
    brand_images: List[str] = Field(..., min_items=1, max_items=5)
    optional_text: Optional[str] = Field(None, max_length=1000)
    target_platform: str = "instagram_reels"
    target_duration_seconds: int = Field(15, ge=5, le=60)
    video_style: Optional[str] = "clean_commercial"

class StoryboardFramesRequest(BaseModel):
    scenes: List[Dict[str, Any]]
    brand_images: List[str] = Field(default_factory=list, max_items=5)

class CreativeStoryboardRequest(BaseModel):
    brief: str = Field(..., min_length=10, max_length=2000)
    reference_images: List[str] = Field(default_factory=list, max_items=5)
    target_platform: str = "instagram_reels"
    target_duration_seconds: int = Field(15, ge=5, le=60)
    # None (the describe-it UI's default — it has no style picker) lets the
    # model infer the best-fitting style from the brief itself; pass a slug
    # to force one instead.
    video_style: Optional[str] = None
    # Set only when regenerating from a hand-edited creative_direction — see
    # VideoCreativeService.generate_creative_storyboard's own docstring.
    creative_direction_override: Optional[str] = Field(None, max_length=2000)

class CreativeFramesRequest(BaseModel):
    scenes: List[Dict[str, Any]]
    reference_images: List[str] = Field(default_factory=list, max_items=5)

async def _resolve_tiktok_connection(db, user_id: str, brand_id: Optional[str] = None):
    """See tiktok_direct_service.resolve_tiktok_connection."""
    from app.agents.social_media_manager.services.tiktok_direct_service import resolve_tiktok_connection
    return await resolve_tiktok_connection(db, user_id, brand_id)


async def _brand_connection(db, user_id: str, brand_id: Optional[str], query: dict, projection: dict):
    """The connection a brand's post goes out with: that brand's own, else one not tied to
    any brand — never another brand's (the rule publish_dispatch.preferred_direct_facebook
    uses). Without a brand it is any of the user's connections, as before."""
    base = {"user_id": user_id, **query}
    if not brand_id:
        return await db["social_connections"].find_one(base, projection)
    return (await db["social_connections"].find_one({**base, "brand_id": brand_id}, projection)
            or await db["social_connections"].find_one(
                {**base, "$or": [{"brand_id": {"$exists": False}}, {"brand_id": None}]}, projection))


class TikTokPostSettingsRequest(BaseModel):
    """The user's choices from the Post to TikTok screen (TikTok Content Sharing
    Guidelines). privacy_level is required with no default; interactions are
    off unless the user turned them on."""
    title: str = ""
    privacy_level: str
    allow_comment: bool = False
    allow_duet: bool = False
    allow_stitch: bool = False
    brand_organic: bool = False
    brand_content: bool = False
    description: str = ""   # photo posts only — the caption under the photo(s)


class PublishTikTokPhotoDraftRequest(BaseModel):
    draft_id: str
    tiktok: TikTokPostSettingsRequest


class PublishVideoDraftRequest(BaseModel):
    draft_id: str
    platform: str   # "instagram_reels" | "facebook_reels" | "tiktok"
    caption: Optional[str] = None
    tiktok: Optional[TikTokPostSettingsRequest] = None   # required when platform == "tiktok"

class VideoFromStoryboardRequest(BaseModel):
    storyboard: Dict[str, Any]
    brand_images: List[str] = Field(default_factory=list, max_items=5)
    # Engineering-brief routing (§2): the caller picks an OUTCOME, never a raw
    # model id — one of video_generation_service.OUTCOME_ROUTES's keys (e.g.
    # "quick_video", "animate_product"). The actual model is an implementation
    # detail resolved server-side, with its own brief-specified fallback.
    outcome: str = "quick_video"
    # Only consulted when the outcome routes to the talking-avatar model
    # (currently "talking_dialogue") — one of video_generation_service.
    # AVATAR_VOICES or .NIGERIAN_VOICE_REFS. Ignored by every other outcome.
    avatar_voice: str = "Sarah"

class ContentGenerationRequest(BaseModel):
    seed_content: str = Field(..., min_length=10, max_length=5000)
    platforms: List[str] = Field(..., min_items=1, max_items=5)
    seed_type: str = "text"
    include_images: bool = False
    image_model: Optional[str] = None  # e.g. "fal-ai/flux-pro/v1.1", "fal-ai/flux/dev", "fal-ai/ideogram/v3", or None (default Imagen)
    brand_context: Optional[BrandContextRequest] = None
    reference_image: Optional[str] = None  # DEPRECATED: use reference_images. Kept for backward compatibility.
    reference_images: Optional[List[str]] = None  # base64 data URLs uploaded by user for contextual reference (multiple supported)
    # Parallel to reference_images (same length, same order). Each entry: optional
    # "label" (what this image IS — "product", "background", "logo" — fed into the
    # multi-reference prompt when combining) and optional "remove_background" (per-
    # image override; unset means the mode-based default: strip for a single image,
    # keep as-is for multiple — see ImageContentService._generate_platform_image).
    # Whether images get COMBINED into one output vs. only the first one used is not
    # a separate flag — it's inferred from how many images the frontend actually
    # sends: the user ticks which uploads to include, and the count IS the mode.
    reference_image_meta: Optional[List[Dict[str, Any]]] = None
    slide_image_map: Optional[List[Optional[int]]] = None  # carousel only: per-slide index into reference_images (or null for no image). Defaults to cycling image N -> slide N when omitted.
    post_type: str = "feed"   # feed | carousel | story
    # Opt-in, develop-only experiment (default False everywhere): paste the real
    # product cutout onto an AI-generated background instead of asking the AI to
    # redraw the product — see ImageContentService._generate_platform_image_composited.
    use_true_compositing: bool = False
    num_slides: int = 3        # carousel only (2–10; 10 is Instagram's carousel limit)
    acknowledged_incomplete_profile: bool = False  # OPTION 1: User acknowledged incomplete profile warning
    override_cta: Optional[str] = None  # One-time CTA for this generation only (not saved to brand playbook)
    style_override: Optional[List[str]] = None  # One-time visual style slug(s) for this generation only (not saved to brand playbook). Carousel: cycles per slide. Single post: uses the first slug.

class SocialConnectionRequest(BaseModel):
    platforms: List[str] = Field(..., min_items=1, max_items=10)
    source: str = "onboarding"  # "onboarding" | "settings"

class FinalizeConnectionRequest(BaseModel):
    session_token: str
    selected_page_ids: List[str] = Field(..., min_items=1)

class ApprovalRequest(BaseModel):
    draft_ids: List[str] = Field(..., min_items=1)
    schedule_option: str = "save_draft"  # immediate, schedule, save_draft
    scheduled_datetime: Optional[datetime] = None
    approval_notes: Optional[str] = None
    # Required to schedule a TikTok image / carousel post: what the user chose on the Post to TikTok screen.
    tiktok: Optional[TikTokPostSettingsRequest] = None

class DenialRequest(BaseModel):
    draft_ids: List[str] = Field(..., min_items=1)
    denial_reason: str
    request_regeneration: bool = False

class RefinementRequest(BaseModel):
    draft_id: str
    refinements: Dict[str, Any]

class AutoGenerateSettingsRequest(BaseModel):
    enabled: bool
    platforms: List[str] = ["facebook", "instagram"]
    frequency: str = "daily"
    include_images: bool = False
    brand_context: Optional[BrandContextRequest] = None

class ConnectInsightsRequest(BaseModel):
    influencer_id: str
    platform: str                         # "instagram" | "facebook" | "linkedin"
    social_user_id: Optional[str] = None
    insights: Dict[str, Any]              # full AiMediaReportDto payload

class SchedulingRequest(BaseModel):
    draft_ids: List[str] = Field(..., min_items=1)
    scheduled_datetime: datetime
    timezone: str = "UTC"

class GuardrailsRequest(BaseModel):
    avoid_topics: Optional[str] = None
    banned_words: Optional[str] = None
    emoji_usage: Optional[str] = None
    max_hashtags: Optional[str] = None
    compliance_notes: Optional[str] = None

class KeyDateRequest(BaseModel):
    date: str
    label: str

class TeamMemberRequest(BaseModel):
    email: str
    role: str = "Editor"

class BusinessPulseRequest(BaseModel):
    """Time-sensitive 'what's happening right now' fields, saved as a unit from
    their own dedicated panel/endpoint — see /brand-profile/business-pulse."""
    current_period_goal: Optional[str] = None
    current_promotions: Optional[List[str]] = None
    current_campaigns: Optional[List[str]] = None
    business_news_announcements: Optional[List[str]] = None
    recent_milestones: Optional[List[str]] = None
    new_products_services: Optional[List[str]] = None

class BrandProfileRequest(BaseModel):
    # Basics
    brand_name: Optional[str] = None
    industry: Optional[str] = None
    website: Optional[str] = None
    tagline: Optional[str] = None
    product_description: Optional[str] = None
    key_products_services: Optional[List[str]] = None
    # Business Details
    price_range: Optional[str] = None
    unique_selling_proposition: Optional[str] = None
    business_stage: Optional[str] = None  # "" | new | growing | established | market_leader
    business_priorities: Optional[List[str]] = None
    # Identity
    logo_url: Optional[str] = None
    logo_position: Optional[str] = None  # top_left | top_center | top_right | bottom_left | bottom_center | bottom_right | center
    logo_size: Optional[str] = None  # small | medium | large
    brand_colors: Optional[List[str]] = None
    sample_template_urls: Optional[List[str]] = None
    # Personality
    personality_quiz: Optional[Dict[str, str]] = None
    derived_voice: Optional[str] = None
    voice_sample: Optional[str] = None
    platform_tones: Optional[Dict[str, str]] = None
    # None, not True: a partial save (e.g. one Playbook field) must not switch
    # per-platform tones off. Only a save that sends it changes it.
    same_tone_everywhere: Optional[bool] = None
    # Content strategy
    content_pillars: Optional[List[str]] = None
    preferred_formats: Optional[List[str]] = None
    guardrails: Optional[GuardrailsRequest] = None
    cta_styles: Optional[List[str]] = None
    default_link: Optional[str] = None
    # Audience
    audience_age_range: Optional[str] = None
    target_platforms: Optional[List[str]] = None
    primary_goal: Optional[str] = None
    target_audience: Optional[str] = None
    ideal_customer_profile: Optional[str] = None
    # Target Customer Detail — additive to target_audience/ideal_customer_profile above
    customer_gender: Optional[str] = None
    customer_location: Optional[str] = None
    customer_occupation: Optional[str] = None
    customer_income_level: Optional[str] = None
    customer_interests: Optional[List[str]] = None
    customer_pain_points: Optional[List[str]] = None
    customer_needs: Optional[List[str]] = None
    customer_objections: Optional[List[str]] = None
    why_customers_choose_us: Optional[str] = None
    proof_points: Optional[List[str]] = None
    # URI Content Calendar Generation addendum §1-4 — customer psychology
    # fields with no prior slot, distinct from pain_points/needs/objections above
    customer_desires: Optional[List[str]] = None
    customer_fears: Optional[List[str]] = None
    customer_frustrations: Optional[List[str]] = None
    customer_aspirations: Optional[List[str]] = None
    customer_hesitations: Optional[List[str]] = None  # reasons they stall, distinct from objections (reasons they refuse)
    common_questions: Optional[List[str]] = None
    buying_triggers: Optional[List[str]] = None
    words_to_avoid: Optional[List[str]] = None
    # Competitors
    competitor_handles: Optional[List[str]] = None
    # Scheduling
    key_dates: Optional[List[KeyDateRequest]] = None
    posting_cadence: Optional[str] = None
    posting_time_mode: Optional[str] = None
    posting_time_prefs: Optional[Dict[str, str]] = None
    # Approval
    approval_workflow: Optional[str] = None
    approval_channels: Optional[List[str]] = None
    # Slack incoming-webhook URL for Playbook notifications (Telegram's chat id
    # is set only by the bot link flow, never from the client).
    slack_webhook_url: Optional[str] = None
    notification_events: Optional[List[str]] = None
    notification_channel: Optional[str] = None
    # Team
    team_members: Optional[List[TeamMemberRequest]] = None
    # Localisation
    languages: Optional[List[str]] = None
    region: Optional[str] = None
    # Fulfilment & operations (Uri Market Intelligence PRD §7) — feeds
    # relevance scoring's fulfilment_feasibility component; left unset
    # means "unknown," which scoring already treats as 0, never guessed.
    stock_availability: Optional[str] = None   # e.g. "in_stock" | "low_stock" | "out_of_stock" | "made_to_order"
    delivery_capability: Optional[str] = None  # free text, e.g. "same-day in Lagos, 3-5 days nationwide"
    lead_time: Optional[str] = None            # e.g. "2-3 business days"
    budget_ceiling: Optional[float] = None     # the business's own stated ceiling for acting on an opportunity
    margin_band: Optional[str] = None          # "low" | "medium" | "high"
    # Meta
    onboarding_completed: Optional[bool] = False
    # Onboarding save-and-resume — the step's NAME (e.g. "targetCustomerDetail"),
    # not a numeric index; see BrandProfileService.save() for why.
    onboarding_current_step: Optional[str] = None
    # Visual style
    style_selections: Optional[List[str]] = None
    style_prompt_fragments: Optional[List[str]] = None
    style_rotation_index: Optional[int] = None
    ad_format_selections: Optional[List[str]] = None
    ad_format_rotation_index: Optional[int] = None
    selected_custom_guides: Optional[List[str]] = None  # Custom visual guide V1 IDs (array)
    selected_custom_guides_v2: Optional[List[str]] = None  # Custom visual guide V2 IDs (array)
    # Per-platform visual style overrides — additive, optional. A platform
    # with no entry (or an empty list) falls back to the flat fields above
    # unchanged; see _generate_image_bg for the resolution rule. Keyed by
    # the same platform strings _generate_image_bg's own `platform` param
    # receives (instagram/facebook/linkedin/twitter/...).
    style_selections_by_platform: Optional[Dict[str, List[str]]] = None
    selected_custom_guides_by_platform: Optional[Dict[str, List[str]]] = None
    selected_custom_guides_v2_by_platform: Optional[Dict[str, List[str]]] = None
    style_rotation_index_by_platform: Optional[Dict[str, int]] = None
    # Typography
    font_style: Optional[str] = None
    font_style_prompt: Optional[str] = None
    primary_font: Optional[str] = None
    primary_font_prompt: Optional[str] = None
    secondary_font: Optional[str] = None
    secondary_font_prompt: Optional[str] = None
    # Custom font upload is per-slot — primary (headlines) and secondary (body) each
    # keep their OWN gallery of uploaded fonts (new uploads add to it, never discard
    # a prior one), plus which single font from that gallery (if any) is selected.
    # An empty *_custom_font_selected_url means this slot is using its library font
    # (primary_font/secondary_font above) instead.
    primary_custom_fonts: Optional[List[Dict[str, Any]]] = None  # [{url, filename, analysis, directive}]
    primary_custom_font_selected_url: Optional[str] = None
    secondary_custom_fonts: Optional[List[Dict[str, Any]]] = None
    secondary_custom_font_selected_url: Optional[str] = None
    # Feature flags
    canvas_editor_enabled: Optional[bool] = None
    use_v3_prompts: Optional[bool] = None


def _report_sdk_credit_cost(response: Response, ctx: dict, credits: int = 1) -> None:
    """
    For gateway API-key-authenticated requests only: report the credit-equivalent
    cost of this action via a response header, since real wallet deduction is
    deliberately skipped for API-key auth on this branch (the SDK Gateway meters
    and bills these developers instead — see the "skip for API key users" credit
    blocks throughout this file). The SDK Gateway's proxy reads this header to
    meter usage by actual cost instead of a flat per-request count.

    No-ops entirely for JWT/dashboard requests (ctx["auth_type"] != "api_key") —
    never touches their response.
    """
    if ctx.get("auth_type") == "api_key":
        response.headers["X-URI-Credits-Consumed"] = str(credits)

# ==============================================================================
# CONTENT GENERATION ENDPOINTS
# ==============================================================================

class ExpandPromptRequest(BaseModel):
    idea: str
    platforms: List[str] = []
    post_type: str = "feed"
    num_slides: Optional[int] = None
    include_images: bool = False  # ignored: every post gets a visual; the switch is set after the brief
    style_override: Optional[List[str]] = None
    override_cta: Optional[str] = None
    reference_image_labels: Optional[List[str]] = None  # one entry per uploaded photo ("" if unlabelled)


@router.post("/expand-prompt")
async def expand_prompt(
    request: ExpandPromptRequest,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_active_brand_context),
):
    """Turn a short content idea ("happy Mother's Day post") into a fuller
    creative brief guided by the brand's Playbook and the chosen visual style.
    Returned for the owner to review/edit — nothing is generated or charged."""
    from app.agents.social_media_manager.services import prompt_expander

    idea = (request.idea or "").strip()
    if len(idea) < 3:
        raise HTTPException(status_code=400, detail="Write a few words about the post first.")
    profile_result = await BrandProfileService.get(ctx["user_id"], db, brand_id=ctx["brand_id"])
    profile_data = (profile_result.get("responseData") or {}) if profile_result.get("status") else {}
    brand_context = BrandProfileService.to_brand_context(profile_data)
    result = await prompt_expander.expand(
        idea[:5000], brand_context, request.platforms, request.post_type, request.num_slides,
        styles=request.style_override or None,
        cta=(request.override_cta or "").strip() or None,
        photos=[(l or "").strip()[:80] for l in (request.reference_image_labels or [])][:10] or None,
    )
    if not result:
        raise HTTPException(status_code=502, detail="Jane couldn't expand that right now — try again in a moment.")
    return UriResponse.get_single_data_response("expanded_prompt", result)


class ExpandVideoPromptRequest(BaseModel):
    idea: str
    platform: str = ""
    duration_seconds: Optional[int] = None


@router.post("/expand-video-prompt")
async def expand_video_prompt(
    request: ExpandVideoPromptRequest,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_active_brand_context),
):
    """Same job as /expand-prompt above, for the "Describe it" video flow's own brief
    box — a short video idea in, a fuller creative brief out, guided by the brand's
    Playbook. Returned for the owner to review/edit — nothing is generated or charged."""
    from app.agents.social_media_manager.services import prompt_expander

    idea = (request.idea or "").strip()
    if len(idea) < 3:
        raise HTTPException(status_code=400, detail="Describe the video first.")
    profile_result = await BrandProfileService.get(ctx["user_id"], db, brand_id=ctx["brand_id"])
    profile_data = (profile_result.get("responseData") or {}) if profile_result.get("status") else {}
    brand_context = BrandProfileService.to_brand_context(profile_data)
    result = await prompt_expander.expand_video(
        idea[:5000], brand_context, request.platform, request.duration_seconds,
    )
    if not result:
        raise HTTPException(status_code=502, detail="Jane couldn't expand that right now — try again in a moment.")
    return UriResponse.get_single_data_response("expanded_prompt", result)


@router.post("/generate-content")
async def generate_content(
    request: ContentGenerationRequest,
    background_tasks: BackgroundTasks,
    response: Response,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """
    Generate AI-powered social media content with optional images.

    Text content is always returned immediately.
    When include_images=True, images are generated in the background and
    saved to the draft — the frontend can pick them up via GET /content-calendar.

    PRD Credit System:
    - Deducts 1 credit per campaign generation
    - Blocks if credits = 0 (PRD 8: Credit Exhaustion Behavior)
    """
    user_id = ctx["user_id"]
    active_brand_id = ctx["brand_id"]
    # SDK (API key) requests are metered and billed by the SDK Gateway, not the
    # per-user wallet — see _report_sdk_credit_cost. Same behaviour as prod.
    auth_type = ctx.get("auth_type", "jwt")

    print(
        f"🖼️📥 [REF-IMG TRACE] incoming request: post_type={request.post_type!r} "
        f"num_slides={request.num_slides!r} "
        f"reference_image={'<set, len=' + str(len(request.reference_image)) + '>' if request.reference_image else None} "
        f"reference_images_count={len(request.reference_images) if request.reference_images else 0} "
        f"slide_image_map={request.slide_image_map!r}"
    )

    try:
        # ==================== PRD 7.2 & 8: Credit Check ====================
        # Check trial credits first, then paid credits
        from app.services.CreditService import credit_service
        from app.services.TrialService import trial_service

        # Carousels bill 1 credit per slide — computed up front so the checks below
        # and the deduction after generation agree (prod's pre-check, kept).
        _pre_post_type = request.post_type or "feed"
        _pre_num_slides = max(2, min(10, request.num_slides or 3)) if _pre_post_type == "carousel" else 1
        required_credits = _pre_num_slides if _pre_post_type == "carousel" else 1

        is_trial_user = False
        if auth_type != "api_key":
            is_trial_user = await trial_service.has_active_trial(user_id)

        if auth_type != "api_key" and is_trial_user and required_credits > 1:
            # has_active_trial only confirms >0 trial credits. Without this, a carousel's
            # generation (and its real OpenAI cost) would proceed and the later
            # deduct_trial_credit(amount=...) would fail its sufficiency guard silently,
            # leaving the content generated for free. Prod fix, kept.
            trial_status = await trial_service.get_trial_status(user_id)
            if trial_status.credits_remaining < required_credits:
                return JSONResponse(
                    status_code=402,
                    content={
                        "status": False,
                        "responseCode": 402,
                        "responseMessage": (
                            f"This {_pre_num_slides}-slide carousel needs {required_credits} credits, "
                            f"but only {trial_status.credits_remaining} trial credits remain. "
                            "Choose fewer slides or upgrade to continue."
                        ),
                        "responseData": {
                            "credits_remaining": trial_status.credits_remaining,
                            "credits_required": required_credits,
                            "upgrade_url": "/pricing"
                        }
                    }
                )

        if auth_type != "api_key" and not is_trial_user:
            # Paid user path — check subscription/bonus credits for the full cost
            has_credits = await credit_service.check_sufficient_credits(user_id, required=required_credits)
            if not has_credits:
                # PRD 8: "You've run out of credits. Upgrade to continue."
                return JSONResponse(
                    status_code=402,
                    content={
                        "status": False,
                        "responseCode": 402,
                        "responseMessage": "You've run out of credits. Upgrade to continue.",
                        "responseData": {
                            "credits_remaining": 0,
                            "upgrade_url": "/pricing"
                        }
                    }
                )

        # ========== OPTION 1: PROGRESSIVE ENFORCEMENT ==========
        # Load the ACTIVE BRAND's profile (source of truth) — scoped by brand_id so
        # agency brands use their own voice/colors, not the personal brand's.
        profile_result = await BrandProfileService.get(user_id, db, brand_id=active_brand_id)
        profile_data = (profile_result.get("responseData") or {}) if profile_result.get("status") else {}

        if not profile_data and auth_type == "api_key":
            # API key (SDK) users: auto-create a minimal profile instead of blocking
            minimal_profile_data = {
                "brand_name": f"API User {user_id[:8]}",
                "industry": "general_other",
                "brand_colors": ["#C2185B", "#FFFEF2"],
                "style_selections": ["lifestyle_natural"],
                "region": "Global",
                "onboarding_completed": True,
                "created_via": "api_key_auto",
            }
            await BrandProfileService.save(user_id, minimal_profile_data, db, brand_id=active_brand_id)
            print(f"✅ Auto-created minimal profile for API key user {user_id}")
            profile_result = await BrandProfileService.get(user_id, db, brand_id=active_brand_id)
            profile_data = (profile_result.get("responseData") or {}) if profile_result.get("status") else {}

        if not profile_data:
            return UriResponse.error_response(
                f"No brand profile found for user {user_id}. Please complete onboarding first.",
                code=400
            )

        # Check for critical missing fields
        # Empty strings should be treated as missing
        brand_name_value = profile_data.get("brand_name")
        brand_colors_value = profile_data.get("brand_colors")
        industry_value = profile_data.get("industry")

        print(f"\n🔍 BRAND PROFILE DEBUG for user {user_id}:")
        print(f"  brand_name: {repr(brand_name_value)} (empty: {not brand_name_value})")
        print(f"  brand_colors: {repr(brand_colors_value)} (empty: {not (brand_colors_value and len(brand_colors_value) > 0)})")
        print(f"  industry: {repr(industry_value)} (empty: {not industry_value})")

        required_fields = {
            "brand_name": brand_name_value and brand_name_value.strip(),
            "brand_colors": brand_colors_value and len(brand_colors_value) > 0,
            "industry": industry_value and industry_value.strip(),
        }
        missing_fields = [k for k, v in required_fields.items() if not v]

        print(f"  missing_fields: {missing_fields}")
        print(f"  acknowledged_incomplete_profile: {getattr(request, 'acknowledged_incomplete_profile', False)}\n")

        # PROGRESSIVE ENFORCEMENT: Warn but allow generation with intelligent fallbacks
        if missing_fields:
            # Check if user acknowledged incomplete profile
            # API key users auto-acknowledged (they use the SDK, not the frontend modal)
            acknowledged = getattr(request, 'acknowledged_incomplete_profile', False) or auth_type == "api_key"

            if not acknowledged:
                # Return warning response for frontend modal
                implications = {}
                if "brand_colors" in missing_fields:
                    implications["brand_colors"] = "We'll use URI Social's brand colors (Deep Magenta and Ivory)"
                if "industry" in missing_fields:
                    implications["industry"] = "We'll use generic lifestyle styling"
                if "brand_name" in missing_fields:
                    implications["brand_name"] = "We'll use a placeholder brand name"

                return {
                    "status": False,
                    "responseCode": "INCOMPLETE_PROFILE",
                    "responseMessage": "Your brand profile is incomplete. Complete it for better brand consistency, or continue with safe defaults.",
                    "responseData": {
                        "missing_fields": missing_fields,
                        "implications": implications,
                        "can_proceed": True,
                    }
                }

        # Apply intelligent fallbacks for missing fields
        profile_data = _apply_intelligent_fallbacks(profile_data, missing_fields)

        brand_context_dict = BrandProfileService.to_brand_context(profile_data)
        brand_context_dict["user_id"] = user_id
        brand_context_dict["brand_id"] = active_brand_id  # needed so style lookup uses correct brand profile
        brand_context_dict["using_fallbacks"] = len(missing_fields) > 0
        brand_context_dict["fallback_fields"] = missing_fields
        print(f"🖼️  LOGO DEBUG user={user_id}: logo_url={repr(profile_data.get('logo_url'))}, logo_position={repr(profile_data.get('logo_position'))} → brand_context logo_position={repr(brand_context_dict.get('logo_position'))}")

        # Add one-time CTA override if provided (doesn't save to brand playbook)
        if request.override_cta:
            brand_context_dict["override_cta"] = request.override_cta

        # Allow explicit overrides from the request (legacy / power-user path)
        if request.brand_context:
            overrides = request.brand_context.dict(exclude_none=True)
            brand_context_dict = {**brand_context_dict, **overrides}

        post_type = request.post_type or "feed"
        num_slides = max(2, min(10, request.num_slides or 3))

        # ── Reference images: normalise to a list, keep old single-image field working ──
        ref_images: List[str] = request.reference_images or (
            [request.reference_image] if request.reference_image else []
        )
        print(f"🖼️📥 [REF-IMG TRACE] resolved ref_images_count={len(ref_images)}")

        def _slide_reference_index(slide_index: int) -> Optional[int]:
            """Which index into ref_images (if any) a given carousel slide should use.
            Explicit slide_image_map wins; otherwise images cycle 1:1 across slides
            (image 1 -> slide 1, image 2 -> slide 2, wrapping if there are fewer images
            than slides). Carousels stay one-image-per-slide — combining multiple
            references into a single slide isn't part of this feature; that's what
            slide_image_map already gives explicit per-slide control for."""
            if not ref_images:
                print(f"🖼️📥 [REF-IMG TRACE] slide {slide_index}: no ref_images available -> None")
                return None
            if request.slide_image_map is not None and slide_index < len(request.slide_image_map):
                img_idx = request.slide_image_map[slide_index]
                if img_idx is None:
                    print(f"🖼️📥 [REF-IMG TRACE] slide {slide_index}: slide_image_map explicitly maps to None")
                    return None
                if 0 <= img_idx < len(ref_images):
                    print(f"🖼️📥 [REF-IMG TRACE] slide {slide_index}: slide_image_map -> image #{img_idx}")
                    return img_idx
                print(f"🖼️📥 [REF-IMG TRACE] slide {slide_index}: slide_image_map index {img_idx} out of range -> None")
                return None
            picked = slide_index % len(ref_images)
            print(f"🖼️📥 [REF-IMG TRACE] slide {slide_index}: auto-cycle -> image #{picked}")
            return picked

        def _slide_reference_image(slide_index: int) -> Optional[str]:
            idx = _slide_reference_index(slide_index)
            return ref_images[idx] if idx is not None else None

        def _slide_reference_meta(slide_index: int) -> Optional[List[Dict[str, Any]]]:
            """The single-item meta list matching _slide_reference_image's pick, so a
            slide's image still respects its own remove_background preference."""
            idx = _slide_reference_index(slide_index)
            meta = request.reference_image_meta or []
            if idx is None or idx >= len(meta):
                return None
            return [meta[idx]]

        if post_type == "carousel":
            from ..services.carousel_generation_service import CarouselGenerationService
            # force_num_slides=True — this is the interactive "Create Post" flow
            # (ContentGeneratorForm.tsx), which always sends a real, deliberate
            # value (2-10, defaulting to 3 if untouched — see num_slides above).
            # Without this flag, generate()'s own default value (also 3) is
            # indistinguishable from "user explicitly picked 3," so picking 3
            # silently fell through to content-based auto-detection instead —
            # confirmed live: a caption mentioning "5 tips" produced 7 slides
            # (5 + hook + CTA) when the user had picked 3. Every other explicit
            # value (2/4/5) was already respected correctly; only 3 collided
            # with the sentinel. Auto-generate (AutoGenerateTab) never reaches
            # this call at all, and the separate v1-calendar draft-from-day
            # carousel path deliberately still omits this flag — it relies on
            # auto-detection since it has no slide-count picker of its own.
            result = await CarouselGenerationService.generate_multi_platform(
                user_id=user_id,
                seed_content=request.seed_content,
                platforms=request.platforms,
                brand_context=brand_context_dict,
                num_slides=num_slides,
                db=db,
                force_num_slides=True,
            )
        else:
            # story uses standard text gen but we tag it after; feed is unchanged
            result = await ContentGenerationService.generate_multi_platform_content(
                user_id=user_id,
                seed_content=request.seed_content,
                platforms=request.platforms,
                seed_type=request.seed_type,
                brand_context=brand_context_dict,
                db=db,
                reference_image=ref_images[0] if ref_images else None,
            )

        # Stamp the ACTIVE BRAND on the request + every draft so content is isolated
        # per brand (agency brands never show another brand's drafts).
        if result.get("status"):
            _rd = result.get("responseData", {})
            _req_id = _rd.get("request_id")
            _d_ids = [d["id"] for d in _rd.get("drafts", []) if d.get("id")]
            if _req_id:
                await db["content_requests"].update_one(
                    {"id": _req_id}, {"$set": {"brand_id": active_brand_id}}
                )
            if _d_ids:
                await db["content_drafts"].update_many(
                    {"id": {"$in": _d_ids}}, {"$set": {"brand_id": active_brand_id}}
                )
            for d in _rd.get("drafts", []):
                d["brand_id"] = active_brand_id

        # Tag post_type on all resulting drafts in DB
        if result.get("status") and post_type != "feed":
            drafts = result.get("responseData", {}).get("drafts", [])
            draft_ids = [d["id"] for d in drafts if d.get("id")]
            if draft_ids:
                await db["content_drafts"].update_many(
                    {"id": {"$in": draft_ids}},
                    {"$set": {"post_type": post_type}},
                )
                for d in drafts:
                    d["post_type"] = post_type

        # ==================== PRD 7.2: Credit Deduction ====================
        # Deduct credits after successful generation
        # PRD 3.1: Text-only posts = 1 credit, Carousel = 1 credit per image
        if result.get("status"):
            request_id = result.get("responseData", {}).get("request_id")
            drafts = result.get("responseData", {}).get("drafts", [])

            # Calculate credits to deduct based on content type
            if post_type == "carousel":
                # Carousel: 1 credit per slide/image (default 3 slides if not specified)
                credits_to_deduct = len(drafts) if drafts else num_slides
            else:
                # Text-only posts (feed, story): 1 credit total
                credits_to_deduct = 1

            if auth_type == "api_key":
                # No wallet deduction for SDK requests: report the cost to the gateway instead.
                _report_sdk_credit_cost(response, ctx, credits=credits_to_deduct)
            elif request_id:
                if is_trial_user:
                    await trial_service.deduct_trial_credit(
                        user_id=user_id,
                        campaign_id=request_id,
                        reason="campaign_generation",
                        amount=credits_to_deduct,
                    )
                    print(f"✅ Deducted {credits_to_deduct} trial credit(s) from user {user_id} for campaign {request_id} (post_type={post_type})")
                else:
                    await credit_service.deduct_credit(
                        user_id=user_id,
                        campaign_id=request_id,
                        reason="campaign_generation",
                        retry_count=0,  # Initial generation (not a retry)
                        amount=credits_to_deduct,
                    )
                    print(f"✅ Deducted {credits_to_deduct} credit(s) from user {user_id} for campaign {request_id} (post_type={post_type})")

            # Notification PRD 4.2: Content created notification
            try:
                from app.services.NotificationService import notification_service
                drafts_data = result.get("responseData", {}).get("drafts", [])
                platforms_str = ", ".join(set(d.get("platform", "") for d in drafts_data if d.get("platform")))
                preview = drafts_data[0].get("content", "")[:120] if drafts_data else ""
                background_tasks.add_task(
                    notification_service.notify_content_created,
                    user_id=user_id,
                    content_preview=preview,
                    platforms=platforms_str,
                    campaign_id=request_id or "",
                    brand_id=active_brand_id,
                )
            except Exception as e:
                print(f"⚠️ Content created notification failed: {e}")

        # If images were requested, mark drafts as has_image=True immediately so the
        # frontend shimmer shows right away, then kick off background generation.
        if request.include_images and result.get("status"):
            drafts = result.get("responseData", {}).get("drafts", [])
            draft_ids = [d["id"] for d in drafts if d.get("id")]
            if draft_ids:
                await db["content_drafts"].update_many(
                    {"id": {"$in": draft_ids}},
                    {"$set": {"has_image": True, "image_failed": False}},
                )
                # Mirror the flag in the response so the frontend sees it immediately
                for d in drafts:
                    d["has_image"] = True

            # Per-slide LIBRARY style rotation is a pure function of slide_index,
            # so it's resolved independently inside _generate_image_bg() with no
            # race. Custom visual guide + CTA are genuinely shared carousel-wide
            # state though, so those are resolved exactly once here, before any
            # per-slide task is created — see _resolve_carousel_shared_context's
            # docstring for why this moved out of _generate_image_bg().

            # FastAPI's BackgroundTasks runs queued tasks one at a time, in order —
            # with several drafts that serializes their image generation instead of
            # overlapping it. Fire each draft's (or slide's) generation as its own
            # asyncio task so they actually run concurrently. Keep references so
            # nothing gets garbage-collected mid-flight.
            # Structural fix, not a one-off: everything between the optimistic
            # has_image=True write above and the asyncio.create_task calls
            # below can throw (carousel style resolution, a missing dict key,
            # anything) — when it does, the outer except below turns it into
            # a 500 for the whole request, but the has_image=True write
            # already happened and nothing is left to ever flip image_failed,
            # since the one background task that would do that never got
            # created. The draft sits there "generating" forever with no
            # path to resolve. Wrap the setup itself so any failure here
            # marks every draft this batch touched as image_failed instead
            # of leaving it stuck — confirmed live on the content-calendar
            # version of this exact same pattern (content_calendar_v2_router.py).
            _bg_image_tasks: List[asyncio.Task] = []
            try:
                for draft in drafts:
                    if post_type == "carousel":
                        slides = draft.get("slides") or []
                        # Pass total_slides and carousel_id for visual continuity
                        total_slides = len(slides)
                        carousel_id = draft["id"]  # All slides share same carousel_id
                        carousel_brand_context = await _resolve_carousel_shared_context(
                            db=db,
                            brand_context=brand_context_dict,
                            style_override=request.style_override,
                            carousel_id=carousel_id,
                            platform=draft["platform"],
                        )
                        for slide_index, slide in enumerate(slides):
                            # Combine slide-specific content with original seed for richer context
                            slide_content = f"{slide.get('headline', '')} {slide.get('body', '')}".strip()
                            # Preserve original seed content for elegant, contextual image generation
                            # Format: "Original context: {seed}. This slide focuses on: {slide headline and body}"
                            enriched_seed = f"{request.seed_content}. This slide: {slide_content}"
                            _bg_image_tasks.append(asyncio.create_task(_generate_image_bg(
                                draft_id=draft["id"],
                                platform=draft["platform"],
                                content=slide_content or draft["content"],
                                seed_content=enriched_seed,  # Use enriched seed with both original context and slide-specific focus
                                brand_context=carousel_brand_context,
                                db=db,
                                reference_image=_slide_reference_image(slide_index),
                                reference_image_meta=_slide_reference_meta(slide_index),
                                post_type=post_type,
                                slide_index=slide_index,
                                image_model=request.image_model,
                                total_slides=total_slides,
                                carousel_id=carousel_id,
                                style_override=request.style_override,
                                use_true_compositing=request.use_true_compositing,
                            )))
                    else:
                        _bg_image_tasks.append(asyncio.create_task(_generate_image_bg(
                            draft_id=draft["id"],
                            platform=draft["platform"],
                            content=draft["content"],
                            seed_content=request.seed_content,
                            brand_context=brand_context_dict,
                            db=db,
                            reference_image=ref_images[0] if ref_images else None,
                            reference_images=ref_images,
                            reference_image_meta=request.reference_image_meta,
                            post_type=post_type,
                            image_model=request.image_model,
                            style_override=request.style_override,
                            use_true_compositing=request.use_true_compositing,
                        )))
            except Exception as image_setup_error:
                print(
                    f"❌ [generate_content] image task setup failed before any background "
                    f"task started for user={user_id}: {image_setup_error}\n{traceback.format_exc()}"
                )
                if draft_ids:
                    await db["content_drafts"].update_many(
                        {"id": {"$in": draft_ids}},
                        {"$set": {"image_failed": True, "updated_at": datetime.utcnow()}},
                    )
                _bg_image_tasks = []

            _BG_IMAGE_TASKS.update(_bg_image_tasks)
            for t in _bg_image_tasks:
                t.add_done_callback(_BG_IMAGE_TASKS.discard)

        return result

    except Exception as e:
        error_detail = str(e) or repr(e)
        print(f"❌ generate_content error for user={user_id}: {error_detail}\n{traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=error_detail)

@router.post("/regenerate-content/{draft_id}")
async def regenerate_content(
    draft_id: str,
    feedback: Optional[str] = None,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token)
):
    """Regenerate content with optional feedback"""
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")
    
    try:
        result = await ApprovalWorkflowService.regenerate_content(
            db=db,
            user_id=user_id,
            draft_id=draft_id,
            regeneration_feedback=feedback
        )
        return result
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
def _upload_slide_image_indices(
    num_images: int, num_slides: Any = None, slide_image_map: Any = None
) -> List[int]:
    """Which uploaded image (by index) each carousel slide shows.

    Mirrors Create Post: the user picks a slide count (2-10, Instagram's
    limit) and optionally which image goes on each slide. Unset or invalid
    entries fall back to cycling the uploads (image 1 -> slide 1, ...).
    With no slide count given it's one slide per upload, as before.
    """
    if num_images <= 0:
        return []
    try:
        count = max(2, min(10, int(num_slides))) if num_slides else num_images
    except (TypeError, ValueError):
        count = num_images
    mapping = slide_image_map if isinstance(slide_image_map, list) else []
    indices = []
    for i in range(count):
        chosen = mapping[i] if i < len(mapping) else None
        if isinstance(chosen, int) and not isinstance(chosen, bool) and 0 <= chosen < num_images:
            indices.append(chosen)
        else:
            indices.append(i % num_images)
    return indices


@router.post("/upload-user-content")
async def upload_user_content(
    request: Dict[str, Any],
    background_tasks: BackgroundTasks,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """
    Upload user-provided media (images/videos) and generate captions using brand playbook.

    User uploads their own photos/videos, AI analyzes them and writes captions.
    No AI image generation - uses uploaded media as-is.

    PRD: User Uploaded Content Workflow
    - Step 1: User uploads images/videos
    - Step 2: AI analyzes uploaded media (vision)
    - Step 3: AI generates captions using brand playbook
    - Step 4: Creates drafts with uploaded media URLs
    - Step 5: User can schedule/publish (existing workflow)
    """
    user_id = ctx["user_id"]
    active_brand_id = ctx["brand_id"]

    try:
        # Parse request
        uploaded_media = request.get("uploaded_media", [])
        context_text = request.get("context_text", "")
        platforms = request.get("platforms", [])
        post_type = request.get("post_type", "feed")
        # Carousel only, same idea as Create Post: how many slides, and which
        # uploaded image (by index) each slide shows. Both optional — without
        # them it's one slide per upload, in upload order, as before.
        requested_num_slides = request.get("num_slides")
        slide_image_map = request.get("slide_image_map")

        # New options: logo and CTA overlays
        add_logo = request.get("add_logo", False)
        add_cta = request.get("add_cta", False)
        custom_cta = request.get("custom_cta", "")  # If provided, use this instead of default
        logo_position_override = request.get("logo_position_override", "")  # User can override logo position for this upload

        print(f"📥 Upload content request:")
        print(f"   add_logo: {add_logo}")
        print(f"   add_cta: {add_cta}")
        print(f"   custom_cta: {custom_cta}")
        print(f"   logo_position_override: {logo_position_override}")
        print(f"   num_media: {len(uploaded_media)}")

        if not uploaded_media:
            raise HTTPException(status_code=400, detail="No media uploaded")
        if not platforms:
            raise HTTPException(status_code=400, detail="No platforms selected")

        # Credit check (same as generate-content)
        from app.services.CreditService import credit_service
        from app.services.TrialService import trial_service

        is_trial_user = await trial_service.has_active_trial(user_id)

        if not is_trial_user:
            has_credits = await credit_service.check_sufficient_credits(user_id)
            if not has_credits:
                return JSONResponse(
                    status_code=402,
                    content={
                        "status": False,
                        "responseCode": 402,
                        "responseMessage": "You've run out of credits. Upgrade to continue.",
                        "responseData": {"credits_remaining": 0, "upgrade_url": "/pricing"}
                    }
                )

        # Upload media to Cloudinary
        from ..services.user_media_storage_service import UserMediaStorageService

        print(f"📤 Uploading {len(uploaded_media)} user media files...")
        uploaded_items = await UserMediaStorageService.upload_user_media(uploaded_media, user_id)
        media_urls = [item["url"] for item in uploaded_items]
        video_urls = {item["url"] for item in uploaded_items if item["is_video"]}
        print(f"✅ All media uploaded successfully: {len(media_urls)} URLs ({len(video_urls)} video)")

        # Load brand profile (needed for logo/CTA overlays)
        profile_result = await BrandProfileService.get(user_id, db, brand_id=active_brand_id)
        profile_data = (profile_result.get("responseData") or {}) if profile_result.get("status") else {}
        brand_context_dict = BrandProfileService.to_brand_context(profile_data)

        # Parallel to (post-overlay) media_urls once the block below runs —
        # stays all-None (one per original upload) when no overlay was
        # requested at all, so the draft-tagging step further down can
        # always safely index into it regardless of add_logo/add_cta.
        item_logo_backgrounds = [None] * len(media_urls)

        # Apply logo and/or CTA overlays if requested
        if add_logo or add_cta:
            print(f"🖼️  Applying overlays: logo={add_logo}, cta={add_cta}")
            from ..services.image_content_service import ImageContentService
            import base64
            import requests
            import io
            from PIL import Image

            processed_media_urls = []
            # Parallel to processed_media_urls — None for any item that didn't
            # get a logo (no logo configured, overlay failed, or a video that
            # skipped this loop entirely), else {"background_url", "logo_placement"}
            # so Move Logo (LogoRepositionService) can reposition it later the
            # same way it already works for AI-generated posts.
            item_logo_backgrounds = []
            for media_url in media_urls:
                if media_url in video_urls:
                    # Logo/CTA overlay here is PIL-based (single still frame) — no
                    # video support, and downloading a video just to skip it wastes
                    # the request. Pass the upload through untouched.
                    processed_media_urls.append(media_url)
                    item_logo_backgrounds.append(None)
                    continue
                try:
                    # Download the uploaded image
                    resp = requests.get(media_url, timeout=10)
                    resp.raise_for_status()
                    img = Image.open(io.BytesIO(resp.content)).convert("RGBA")

                    # CTA overlay applies FIRST, logo LAST — the opposite of
                    # intuition, but it means the image saved as this item's
                    # "background" (captured right before the logo goes on,
                    # below) already has the CTA text baked in and only the
                    # logo missing, matching exactly what Move Logo needs to
                    # recomposite from. CTA has no reposition UI of its own,
                    # so baking it in early is fine.
                    if add_cta:
                        # Determine CTA text (same logic as normal image generation)
                        cta_text = None
                        if custom_cta:
                            # Use custom CTA if provided
                            cta_text = custom_cta
                        else:
                            # Use brand playbook CTA logic — same _pick_rotating_cta
                            # every other generation path uses, not a one-off copy
                            # that can drift (this one used to use random.choice,
                            # so the same brand got a different CTA rotation
                            # behaviour here than everywhere else it posted from).
                            _cta_rotation_index = int(brand_context_dict.get("cta_rotation_index", 0) or 0)
                            cta_text, _cta_next_index = _pick_rotating_cta(
                                brand_context_dict.get("cta_styles"), _cta_rotation_index,
                                brand_context_dict.get("default_link"),
                            )
                            if _cta_next_index != _cta_rotation_index:
                                _cta_scope = {"brand_id": active_brand_id} if active_brand_id else {"user_id": user_id}
                                await db["brand_profiles"].update_one(
                                    _cta_scope, {"$set": {"cta_rotation_index": _cta_next_index}}
                                )

                        print(f"🎯 CTA text determined: '{cta_text}'")

                        if cta_text:
                            # Use AI vision to find best position, then PIL to draw text
                            print(f"🔄 Using AI vision to find best CTA position: '{cta_text}'")
                            try:
                                from app.services.AIService import AIService
                                from PIL import ImageDraw, ImageFont

                                # Use AI vision to determine best position for CTA
                                vision_prompt = """Analyze this image to find the best location to add a small call-to-action text.

Consider:
1. Where is there the MOST empty/background space?
2. Avoid areas with text, faces, or important visual elements
3. Look for solid color areas or minimal content zones

Respond with ONLY ONE of these positions:
- top_center
- bottom_center
- top_left
- top_right
- bottom_left
- bottom_right

Choose the position that will cause the LEAST visual disruption."""

                                vision_request = AIService.build_ai_model(
                                    messages=[{
                                        "role": "user",
                                        "content": [
                                            {"type": "text", "text": vision_prompt},
                                            {"type": "image_url", "image_url": {"url": media_url}}
                                        ]
                                    }],
                                    temperature=0.3,
                                )
                                vision_response = await AIService.chat_completion(vision_request)
                                cta_position = vision_response.choices[0].message.content.strip().lower()

                                # Validate position
                                valid_positions = ["top_center", "bottom_center", "top_left", "top_right", "bottom_left", "bottom_right"]
                                if cta_position not in valid_positions:
                                    cta_position = "bottom_center"  # Fallback

                                print(f"✅ AI selected CTA position: {cta_position}")

                                # Draw CTA text using PIL
                                width, height = img.size
                                draw = ImageDraw.Draw(img)

                                # Calculate font size (4-5% of image width for better visibility)
                                font_size = int(width * 0.045)
                                try:
                                    font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", font_size)
                                except:
                                    try:
                                        # Fallback to Arial
                                        font = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial.ttf", font_size)
                                    except:
                                        font = ImageFont.load_default()

                                # Get text bounding box
                                bbox = draw.textbbox((0, 0), cta_text, font=font)
                                text_width = bbox[2] - bbox[0]
                                text_height = bbox[3] - bbox[1]

                                # Calculate position based on AI selection
                                margin = int(width * 0.05)  # 5% margin
                                if "top" in cta_position:
                                    y = margin
                                else:  # bottom
                                    y = height - text_height - margin

                                if "center" in cta_position:
                                    x = (width - text_width) // 2
                                elif "left" in cta_position:
                                    x = margin
                                else:  # right
                                    x = width - text_width - margin

                                # Draw text with subtle drop shadow for depth without looking squeezed
                                # First draw shadow (offset by a few pixels)
                                shadow_offset = 3
                                shadow_color = (0, 0, 0, 120)  # Semi-transparent black shadow

                                # Draw shadow
                                draw.text(
                                    (x + shadow_offset, y + shadow_offset),
                                    cta_text,
                                    font=font,
                                    fill=shadow_color
                                )

                                # Draw main text in white - clean and crisp
                                draw.text(
                                    (x, y),
                                    cta_text,
                                    font=font,
                                    fill="white"
                                )

                                print(f"✅ CTA text drawn at {cta_position}: '{cta_text}'")

                            except Exception as cta_err:
                                print(f"⚠️ CTA overlay failed: {cta_err}, skipping CTA")

                    # Apply logo overlay if requested — LAST, after any CTA, so
                    # img_b64 captured right here (pre-logo) is exactly the
                    # "background" Move Logo recomposites onto later.
                    item_background_url = None
                    item_logo_placement = None
                    if add_logo and brand_context_dict.get('logo_url'):
                        logo_size = brand_context_dict.get('logo_size', 'small')

                        # Convert image to base64 up front — needed either way,
                        # and this is the pre-logo background itself.
                        buf = io.BytesIO()
                        img.convert("RGB").save(buf, format="JPEG", quality=95)
                        img_b64 = base64.b64encode(buf.getvalue()).decode()
                        pre_logo_bytes = buf.getvalue()

                        if logo_position_override:
                            # User manually selected position for this upload — respect it, no AI second-guessing
                            logo_position = logo_position_override
                            print(f"🎨 Using user-selected logo position: {logo_position}")
                            img_b64_with_logo, logo_geometry = ImageContentService._overlay_logo(
                                img_b64, brand_context_dict['logo_url'], logo_position, logo_size, return_geometry=True
                            )
                        else:
                            # Rank candidate corners by actual pixel busyness (deterministic,
                            # not an AI guess — see rank_overlay_positions_cv docstring), then
                            # place + verify, retrying the next candidate if it still overlaps
                            # something the pixel analysis alone didn't catch (e.g. a face on
                            # a flat-coloured background). Note: ranked against the ORIGINAL
                            # download (resp.content), not the CTA-overlaid img — conflict
                            # checking below still runs against the actual composited
                            # candidate, so a logo landing on CTA text still gets caught.
                            print(f"📐 Ranking candidate logo positions by pixel busyness...")
                            candidates = ImageContentService.rank_overlay_positions_cv(resp.content)

                            img_b64_with_logo = None
                            logo_geometry = None
                            logo_position = brand_context_dict.get('logo_position', 'bottom_right')
                            for attempt_position in candidates[:3]:
                                attempt_b64, attempt_geometry = ImageContentService._overlay_logo(
                                    img_b64, brand_context_dict['logo_url'], attempt_position, logo_size, return_geometry=True
                                )
                                conflict = await ImageContentService.composited_overlay_has_conflict(
                                    f"data:image/webp;base64,{attempt_b64}", attempt_position
                                )
                                logo_position = attempt_position
                                img_b64_with_logo = attempt_b64
                                logo_geometry = attempt_geometry
                                if not conflict:
                                    print(f"✅ Logo position accepted: {attempt_position}")
                                    break
                                print(f"↩️ Retrying with next-ranked position after conflict at {attempt_position}")
                            else:
                                print(f"⚠️ All candidate positions showed a conflict — keeping last attempt ({logo_position}) rather than skip the logo")

                        print(f"🎨 Applying logo overlay: position={logo_position}, size={logo_size}")

                        img = Image.open(io.BytesIO(base64.b64decode(img_b64_with_logo))).convert("RGBA")
                        print(f"✅ Logo overlay applied successfully")

                        if logo_geometry:
                            try:
                                from app.utils.s3_upload import upload_bytes as _upload_bg_bytes
                                item_background_url = await _upload_bg_bytes(
                                    pre_logo_bytes, folder=f"uri-social/user-uploads/{user_id}/backgrounds", resource_type="image"
                                )
                                item_logo_placement = logo_geometry
                            except Exception as bg_err:
                                print(f"⚠️ background upload failed for Move Logo on uploaded image: {bg_err}")
                    elif add_logo and not brand_context_dict.get('logo_url'):
                        print(f"⚠️ Logo overlay requested but no logo_url in brand profile")

                    # Upload processed image back to Cloudinary
                    buf = io.BytesIO()
                    img.convert("RGB").save(buf, format="JPEG", quality=95)
                    buf.seek(0)

                    # Re-upload to Cloudinary
                    from app.utils.s3_upload import upload_bytes
                    folder = f"uri-social/user-uploads/{user_id}/processed"
                    processed_url = await upload_bytes(buf.getvalue(), folder=folder, resource_type="image")
                    processed_media_urls.append(processed_url)
                    item_logo_backgrounds.append(
                        {"background_url": item_background_url, "logo_placement": item_logo_placement}
                        if item_background_url and item_logo_placement else None
                    )
                    print(f"✅ Applied overlays to image {len(processed_media_urls)}/{len(media_urls)}")

                except Exception as e:
                    print(f"⚠️ Overlay processing failed for image, using original: {e}")
                    processed_media_urls.append(media_url)
                    item_logo_backgrounds.append(None)

            # Use processed URLs
            media_urls = processed_media_urls

        # Analyze uploaded media with vision
        # Build comprehensive analysis of all uploaded media
        vision_analyses = []
        for idx, media_url in enumerate(media_urls):
            if media_url in video_urls:
                # The vision model takes still images via image_url — pointing it at
                # a video file fails every time (and did, silently, before this: the
                # request went out, errored, and was swallowed by the except below).
                # No frame-extraction step exists yet, so skip straight to relying on
                # context_text for this item instead of burning an API call on a
                # guaranteed failure.
                vision_analyses.append(f"[Media {idx + 1}]: (video upload — visual analysis not available; caption based on provided context)")
                print(f"⏭️  Skipping vision analysis for video {idx + 1}/{len(media_urls)}")
                continue
            print(f"🔍 Analyzing media {idx + 1}/{len(media_urls)}...")
            try:
                vision_prompt = f"""Analyze this uploaded image/video for social media content generation.

USER'S CONTEXT: {context_text if context_text else 'No additional context provided'}

Provide a detailed description including:
1. Main subject/content (what's shown?)
2. Visual style (colors, mood, setting, composition)
3. Key features or details that stand out
4. Target audience (who would this appeal to?)
5. Emotional tone (what feeling does it evoke?)
6. Any text/branding visible in the media
7. Suggested content angle (how should we talk about this?)

Be specific and descriptive to help write engaging captions."""

                from app.services.AIService import AIService
                vision_request = AIService.build_ai_model(
                    messages=[{
                        "role": "user",
                        "content": [
                            {"type": "text", "text": vision_prompt},
                            {"type": "image_url", "image_url": {"url": media_url}}
                        ]
                    }],
                    temperature=0.5,
                )
                vision_response = await AIService.chat_completion(vision_request)

                if isinstance(vision_response, dict) and "error" in vision_response:
                    print(f"⚠️ Vision analysis failed for media {idx + 1}: {vision_response['error']}")
                else:
                    analysis = vision_response.choices[0].message.content.strip()
                    vision_analyses.append(f"[Media {idx + 1}]: {analysis}")
                    print(f"✅ Analyzed media {idx + 1}")

            except Exception as e:
                print(f"⚠️ Vision analysis error for media {idx + 1}: {e}")

        # Build enriched seed content
        enriched_seed_content = f"""USER'S UPLOADED CONTENT:

{chr(10).join(vision_analyses)}

USER PROVIDED CONTEXT: {context_text if context_text else 'None provided'}

Create engaging social media captions for THIS UPLOADED CONTENT. Base your writing on what's actually shown in the images/videos above."""

        # Generate captions for each platform (reuse existing content generation)
        result = await ContentGenerationService.generate_multi_platform_content(
            user_id=user_id,
            seed_content=enriched_seed_content,
            platforms=platforms,
            seed_type="uploaded_media",
            brand_context=brand_context_dict,
            db=db,
        )

        # Tag drafts with uploaded media and brand
        if result.get("status"):
            _rd = result.get("responseData", {})
            _req_id = _rd.get("request_id")
            _d_ids = [d["id"] for d in _rd.get("drafts", []) if d.get("id")]

            if _req_id:
                await db["content_requests"].update_one(
                    {"id": _req_id},
                    {"$set": {"brand_id": active_brand_id, "content_source": "user_uploaded"}}
                )

            if _d_ids:
                # Attach uploaded images to drafts so they can be published.
                # TikTok gets its own 9:16 copies of any IMAGE uploads, the whole
                # picture fitted on a blurred backdrop, never cropped (see
                # ImageContentService.crop_and_reupload_for_tiktok) — TikTok's own
                # client auto-crops anything off-ratio when it actually posts and
                # cuts text off at the sides, so this makes the draft preview match
                # what goes live. Video uploads pass through untouched (PIL can't
                # reshape a video file). Every other platform keeps the original
                # upload byte-for-byte.
                drafts_list = _rd.get("drafts", [])
                tiktok_media_urls = None
                if any(d.get("platform") == "tiktok" for d in drafts_list):
                    from ..services.image_content_service import ImageContentService
                    tiktok_media_urls = [
                        url if url in video_urls
                        else await ImageContentService.crop_and_reupload_for_tiktok(url, user_id)
                        for url in media_urls
                    ]

                for d in drafts_list:
                    draft_id = d.get("id")
                    if not draft_id:
                        continue
                    is_tiktok_cropped = d.get("platform") == "tiktok" and tiktok_media_urls
                    urls_for_platform = tiktok_media_urls if is_tiktok_cropped else media_urls
                    # item_logo_backgrounds was captured against the ORIGINAL
                    # (pre-fit) images, indexed to media_urls — TikTok's own
                    # 9:16 copies have different dimensions, so a
                    # saved pixel box wouldn't line up with them. Move Logo
                    # just isn't offered on a TikTok draft from this flow; every
                    # other platform's slides/image are byte-for-byte the
                    # originals this geometry was computed against.
                    backgrounds_for_platform = None if is_tiktok_cropped else item_logo_backgrounds

                    if post_type == "carousel":
                        # One slide per uploaded image, in the exact shape both
                        # DraftCard (isCarousel = slides.length > 0) and publish
                        # logic (approval_workflow_service reads draft.slides)
                        # expect. A prior "carousel_images" field here was never
                        # read by either, so uploaded carousels silently
                        # rendered/published as a single post.
                        #
                        # KNOWN LIMITATION: slides only carry image_url — there's
                        # no per-slide video_url in this schema or in DraftCard's
                        # carousel rendering, so a video uploaded into a carousel
                        # still ends up here and will fail to render. Fixing that
                        # needs a per-slide video field added on the frontend too;
                        # out of scope here.
                        slides = []
                        for i, img_idx in enumerate(
                            _upload_slide_image_indices(len(urls_for_platform), requested_num_slides, slide_image_map)
                        ):
                            url = urls_for_platform[img_idx]
                            slide = {"headline": "", "body": "", "image_url": url, "image_failed": False}
                            bg = backgrounds_for_platform[img_idx] if backgrounds_for_platform else None
                            if bg:
                                slide["background_image_url"] = bg["background_url"]
                                slide["logo_placement"] = bg["logo_placement"]
                            slides.append(slide)
                        update_fields = {
                            "brand_id": active_brand_id,
                            "content_source": "user_uploaded",
                            "uploaded_media_urls": urls_for_platform,
                            "post_type": post_type,
                            "slides": slides,
                        }
                    else:
                        # For single post: use the first uploaded item as the main
                        # media. DraftCard only renders a <video> element when
                        # draft.video_url is set (isReel = post_type === 'reel' ||
                        # !!draft.video_url) — anything else, including a video's
                        # own URL, gets rendered in an <img> tag and fails to load.
                        # Route video uploads to video_url so the existing player
                        # picks them up correctly instead of showing as a broken
                        # image.
                        first_url = urls_for_platform[0] if urls_for_platform else None
                        is_first_video = first_url in video_urls if first_url else False
                        update_fields = {
                            "brand_id": active_brand_id,
                            "content_source": "user_uploaded",
                            "uploaded_media_urls": urls_for_platform,
                            "post_type": post_type,
                            "image_url": None if is_first_video else first_url,
                            "video_url": first_url if is_first_video else None,
                        }
                        first_bg = backgrounds_for_platform[0] if backgrounds_for_platform and not is_first_video else None
                        if first_bg:
                            update_fields["background_image_url"] = first_bg["background_url"]
                            update_fields["logo_placement"] = first_bg["logo_placement"]

                    await db["content_drafts"].update_one({"id": draft_id}, {"$set": update_fields})
                    d.update(update_fields)

        # Deduct credits (cheaper than full generation since no image gen)
        if result.get("status"):
            request_id = result.get("responseData", {}).get("request_id")
            credits_to_deduct = 1  # 1 credit - no AI image generation cost (cheaper than full generation)

            if request_id:
                if is_trial_user:
                    await trial_service.deduct_trial_credit(
                        user_id=user_id,
                        campaign_id=request_id,
                        reason="upload_user_content",
                        amount=credits_to_deduct,
                    )
                    print(f"✅ Deducted {credits_to_deduct} trial credit(s) from user {user_id}")
                else:
                    await credit_service.deduct_credit(
                        user_id=user_id,
                        campaign_id=request_id,
                        reason="upload_user_content",
                        retry_count=0,
                        amount=credits_to_deduct,
                    )
                    print(f"✅ Deducted {credits_to_deduct} credit(s) from user {user_id}")

            # Notification
            try:
                from app.services.NotificationService import notification_service
                drafts_data = result.get("responseData", {}).get("drafts", [])
                platforms_str = ", ".join(set(d.get("platform", "") for d in drafts_data if d.get("platform")))
                preview = drafts_data[0].get("content", "")[:120] if drafts_data else ""
                background_tasks.add_task(
                    notification_service.notify_content_created,
                    user_id=user_id,
                    content_preview=preview,
                    platforms=platforms_str,
                    campaign_id=request_id or "",
                    brand_id=active_brand_id,
                )
            except Exception as e:
                print(f"⚠️ Content created notification failed: {e}")

        return result

    except HTTPException:
        raise
    except ValueError as e:
        # UserMediaStorageService.upload_user_media deliberately raises
        # ValueError with plain-English, already-user-safe messages (e.g.
        # "Unsupported file type: image/heic. Use PNG, JPG, WEBP, MP4, MOV.")
        # — written to be shown, not internal detail. A bare
        # HTTPException(detail=...) returns FastAPI's default {"detail": ...}
        # shape, but the frontend reads this app's own {"responseMessage": ...}
        # envelope (already used by the 402 branch above), so this message was
        # silently invisible to the user — always the generic fallback toast
        # instead, with no way to tell what to actually fix.
        print(f"⚠️ upload_user_content validation error for user={user_id}: {e}")
        return JSONResponse(
            status_code=400,
            content={"status": False, "responseCode": 400, "responseMessage": str(e)},
        )
    except Exception as e:
        # Anything NOT one of the known, deliberately-user-facing ValueErrors
        # above is an unexpected failure (a bug, S3/DB/dependency error, ...)
        # whose message was never written with an end user in mind and may
        # describe internals — log it in full server-side, but never forward
        # it to the response.
        error_detail = str(e) or repr(e)
        print(f"❌ upload_user_content error for user={user_id}: {error_detail}\n{traceback.format_exc()}")
        return JSONResponse(
            status_code=500,
            content={
                "status": False,
                "responseCode": 500,
                "responseMessage": "Something went wrong — if the issue persists, contact support.",
            },
        )


@router.get("/download-url")
async def get_download_url(
    url: str = Query(..., description="The media URL to download (must be one of our own S3 objects)"),
    filename: str = Query(..., description="Filename the browser should save the download as"),
    ctx: dict = Depends(get_active_brand_context),
):
    """Replacement for Cloudinary's fl_attachment delivery-URL flag
    (cloudinaryDownload.util.ts) — a plain S3 URL has no equivalent query-string
    trick, so a short-lived presigned GET with ResponseContentDisposition is the
    S3-native way to make the browser save a download under a clean name instead
    of the raw object key. Falls back to the original URL (unsigned) if it isn't
    one of our own S3 objects, so a caller can always just use whatever this
    returns without a special case for "not an S3 URL"."""
    from app.utils.s3_upload import presigned_download_url

    signed = presigned_download_url(url, filename)
    return UriResponse.get_single_data_response("download_url", {"url": signed or url})


# ==============================================================================
# SOCIAL ACCOUNT CONNECTION ENDPOINTS
# ==============================================================================

@router.post("/connect/initiate")
async def initiate_social_connections(
    request: SocialConnectionRequest,
    ctx: dict = Depends(get_flexible_brand_context),
):
    """
    Step 1 of the social connection flow (onboarding step 2).

    Returns Outstand OAuth URLs for each requested platform.
    The frontend opens each auth_url so the user can authorise.
    After authorisation, Outstand redirects back to /connect/callback/outstand.

    Supported platforms: facebook, instagram, linkedin, x/twitter,
    tiktok, youtube, pinterest, threads, bluesky, google_business
    """
    return await SocialAccountService.initiate_connection_flow(
        user_id=ctx["user_id"],
        platforms=request.platforms,
        source=request.source,
        brand_id=ctx["brand_id"],
    )


# ── Connect tickets ─────────────────────────────────────────────────────────────────
# On a phone with the Facebook app, Meta's sign-in can hand off to the app and send the
# person back to us inside Facebook's own browser, where they aren't signed in to Uri
# Social: the app saw no session and showed the login page, and the connection was lost
# (live 2026-11-30, two clients). So before leaving for Meta, the signed-in app asks for
# a ticket naming the user and brand; it travels in the OAuth state, and the callback
# ties what Meta returned to that user. The return page can then finish the connection
# (POST .../finish) in whichever browser it opens, without a Uri Social session.

CONNECT_TICKET_MINUTES = 30
_TICKET_SEP = "~"   # never in a token_urlsafe ticket, nor in "|rerequested"


@router.post("/connect/intent")
async def create_connect_intent(
    body: Dict[str, Any],
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """A ticket for one Meta connect, naming who is connecting and for which brand."""
    import secrets
    platform = body.get("platform")
    if platform not in ("facebook", "instagram", "facebook_ads"):
        raise HTTPException(status_code=400, detail="platform must be facebook, instagram or facebook_ads")
    intent = secrets.token_urlsafe(18)
    await db["connect_intents"].insert_one({
        "intent": intent, "platform": platform, "user_id": ctx["user_id"],
        "brand_id": ctx["brand_id"], "created_at": datetime.utcnow(),
    })
    return UriResponse.get_single_data_response("connect_intent", {"intent": intent})


def _state_with_ticket(source: str, intent: Optional[str]) -> str:
    return f"{source}{_TICKET_SEP}{intent}" if isinstance(intent, str) and intent else source


def _split_ticket(state: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """(source, ticket) from an OAuth state."""
    if state and _TICKET_SEP in state:
        source, intent = state.split(_TICKET_SEP, 1)
        return source, intent or None
    return state, None


async def _ticket_owner(db, intent: Optional[str], platform: str) -> Optional[dict]:
    """{"user_id", "brand_id"} for a live ticket, else None."""
    from datetime import timedelta
    if not intent:
        return None
    doc = await db["connect_intents"].find_one({"intent": intent, "platform": platform})
    if not doc or datetime.utcnow() - doc["created_at"] > timedelta(minutes=CONNECT_TICKET_MINUTES):
        return None
    return {"user_id": doc["user_id"], "brand_id": doc.get("brand_id")}


def _owner_matches(pending: dict, user_id: str) -> None:
    owner = pending.get("owner")
    if owner and owner.get("user_id") != user_id:
        raise HTTPException(status_code=403, detail="This connection was started from another Uri Social account.")


async def _link_inbox_quietly(db, user_id: str, brand_id: Optional[str]) -> None:
    """What the app's own resubscribe call does after a connect, for a return that has no
    session to make that call."""
    try:
        from app.agents.inbox.channels import link_workspace_channels
        await link_workspace_channels(db, user_id, brand_id)
    except Exception as e:
        print(f"[ConnectFinish] inbox link skipped: {e}", flush=True)


@router.get("/connect/facebook-direct/initiate")
async def facebook_direct_initiate(
    source: Optional[str] = Query("settings"),
    rerequest: int = Query(0),
    intent: Optional[str] = Query(None),
):
    """
    Redirect the user's browser to Facebook's OAuth page to connect a Facebook Page
    directly (without Outstand). On completion, Facebook redirects to
    /connect/facebook-direct/callback.
    """
    app_id = settings.META_APP_ID
    if not app_id:
        raise HTTPException(status_code=500, detail="META_APP_ID not configured")

    _base = (settings.PUBLIC_API_URL or settings.URI_GATEWAY_BASE_API_URL).rstrip("/")
    redirect_uri = f"{_base}/social-media/connect/facebook-direct/callback"

    scopes = [
        "pages_show_list",
        "pages_read_engagement",
        "read_insights",
        "pages_manage_posts",
        # Unified Inbox — see the Instagram flow for why these three travel together.
        "pages_messaging",
        "pages_manage_engagement",
        "pages_manage_metadata",
        # Pages that live in a Business portfolio are left out of /me/accounts unless
        # the token carries this — live-reported: 4 Pages on the account, only 3 offered.
        "business_management",
    ]
    # Facebook never asks again for a permission the person once switched off, so a plain
    # reconnect comes back without it every time. rerequest asks for exactly those again.
    # The state carries it so the callback knows not to loop if they decline once more.
    state = _state_with_ticket(source or "settings", intent)
    extra = {"auth_type": "rerequest"} if rerequest else None
    if rerequest:
        state = f"{state}|rerequested"
    return RedirectResponse(
        build_meta_authorize_url(app_id, redirect_uri, scopes, state, settings.FACEBOOK_API_VERSION, extra)
    )


# What the inbox cannot work without: Meta refuses to deliver a Page's events at all
# unless the token has both.
INBOX_SCOPES = ("pages_manage_metadata", "pages_messaging")


async def declined_scopes(client, graph_base: str, token: str) -> list[str]:
    """Permissions the person switched off in Meta's dialog. A permission Meta never
    offered (the app isn't allowed it) doesn't appear at all, which is a different fix."""
    try:
        r = await client.get(f"{graph_base}/me/permissions", params={"access_token": token})
        return [p["permission"] for p in r.json().get("data", []) if p.get("status") == "declined"]
    except Exception:
        return []


_PAGE_FIELDS = "id,name,access_token,picture"


async def _graph_list(client, url: str, params: dict, cap: int = 500) -> list[dict]:
    """Every row of a Graph list edge, following paging.next. Errors end the walk
    quietly — a missing permission just means fewer rows, never a failed connect."""
    rows: list[dict] = []
    next_url, next_params = url, {**params, "limit": 100}
    while next_url and len(rows) < cap:
        try:
            body = (await client.get(next_url, params=next_params)).json()
        except Exception:
            break
        if not isinstance(body, dict) or "error" in body:
            if isinstance(body, dict):
                print(f"[FBPages] {url.rsplit('/', 2)[-2:]} → {body['error'].get('message')}", flush=True)
            break
        rows.extend(body.get("data") or [])
        next_url, next_params = (body.get("paging") or {}).get("next"), None
    return rows


async def fetch_all_facebook_pages(client, graph_base: str, user_token: str) -> list[dict]:
    """The Pages this person can post to. /me/accounts alone misses Pages that sit in a
    Business portfolio (it also stops at 25 without paging), so those are gathered from
    each business's owned_pages / client_pages too. A Page with no access_token can't be
    posted to as the Page, so it's dropped."""
    found: dict[str, dict] = {}

    for p in await _graph_list(client, f"{graph_base}/me/accounts",
                               {"access_token": user_token, "fields": _PAGE_FIELDS}):
        if p.get("id"):
            found[p["id"]] = p
    from_me = len(found)

    businesses = await _graph_list(client, f"{graph_base}/me/businesses",
                                   {"access_token": user_token, "fields": "id,name"}, cap=50)
    for biz in businesses:
        for edge in ("owned_pages", "client_pages"):
            for p in await _graph_list(client, f"{graph_base}/{biz['id']}/{edge}",
                                       {"access_token": user_token, "fields": _PAGE_FIELDS}):
                pid = p.get("id")
                if not pid or (pid in found and found[pid].get("access_token")):
                    continue
                if not p.get("access_token"):
                    # The edge sometimes leaves the token out; ask the Page itself.
                    try:
                        one = (await client.get(f"{graph_base}/{pid}",
                                                params={"access_token": user_token, "fields": _PAGE_FIELDS})).json()
                        if isinstance(one, dict) and one.get("access_token"):
                            p = one
                    except Exception:
                        pass
                found[pid] = p

    pages = [p for p in found.values() if p.get("access_token")]
    print(f"[FBPages] /me/accounts={from_me} businesses={len(businesses)} "
          f"total_with_token={len(pages)} (seen={len(found)})", flush=True)
    return pages


@router.get("/connect/facebook-direct/callback")
async def facebook_direct_callback(
    code: Optional[str] = Query(None),
    state: Optional[str] = Query(None),
    error: Optional[str] = Query(None),
    error_reason: Optional[str] = Query(None),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """
    Facebook OAuth callback for direct Facebook Page connection.
    Exchanges the auth code for a Page access token, picks the first page,
    stores a pending connection, and redirects back to the workspace.
    """
    import urllib.parse
    import httpx
    from datetime import timezone

    web_app_url = settings.WEB_APP_URL.strip("'\"")
    rerequested = bool(state and state.endswith("|rerequested"))
    if rerequested:
        state = state[: -len("|rerequested")]
    state, intent = _split_ticket(state)
    base_redirect = f"{web_app_url}/workspace/?tab=connections"
    if state == "inbox":  # started from the inbox, which finishes the connection itself
        base_redirect = f"{web_app_url}/workspace/?tab=messages&view=connections"

    if error:
        msg = urllib.parse.quote(error_reason or error)
        return RedirectResponse(f"{base_redirect}&connected=false&error={msg}")

    if not code:
        return RedirectResponse(f"{base_redirect}&connected=false&error=missing_code")

    _base = (settings.PUBLIC_API_URL or settings.URI_GATEWAY_BASE_API_URL).rstrip("/")
    redirect_uri = f"{_base}/social-media/connect/facebook-direct/callback"
    app_id = settings.META_APP_ID
    app_secret = settings.META_APP_SECRET
    graph_base = f"https://graph.facebook.com/{settings.FACEBOOK_API_VERSION}"

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            # Step 1: exchange code → short-lived user token
            token_resp = await client.get(
                f"{graph_base}/oauth/access_token",
                params={
                    "client_id": app_id,
                    "client_secret": app_secret,
                    "redirect_uri": redirect_uri,
                    "code": code,
                },
            )
            token_data = token_resp.json()
            if "error" in token_data:
                raise ValueError(f"Token exchange error: {token_data['error'].get('message')}")
            short_token = token_data["access_token"]

            # Step 2: exchange → long-lived user token
            ll_resp = await client.get(
                f"{graph_base}/oauth/access_token",
                params={
                    "grant_type": "fb_exchange_token",
                    "client_id": app_id,
                    "client_secret": app_secret,
                    "fb_exchange_token": short_token,
                },
            )
            ll_data = ll_resp.json()
            long_token = ll_data.get("access_token", short_token)

            declined = [p for p in await declined_scopes(client, graph_base, long_token) if p in INBOX_SCOPES]
            if declined and not rerequested:
                print(f"[FBDirectOAuth] inbox permission(s) declined earlier: {declined} — asking again", flush=True)
                again = f"{_base}/social-media/connect/facebook-direct/initiate?" + urllib.parse.urlencode(
                    {"source": state or "settings", "rerequest": 1, **({"intent": intent} if intent else {})})
                return RedirectResponse(again)
            if declined:
                print(f"[FBDirectOAuth] inbox permission(s) still declined after re-asking: {declined}", flush=True)

            # Step 3: get the user's Facebook Pages (their own and their Business portfolios')
            pages = await fetch_all_facebook_pages(client, graph_base, long_token)

            if not pages:
                err_msg = urllib.parse.quote("No Facebook Pages found. You need a Facebook Page to connect.")
                return RedirectResponse(f"{base_redirect}&connected=false&error={err_msg}")

            # Always let the owner choose which Page(s) to connect — even when there's only
            # one — so nothing is connected until they pick it (live-reported twice: first
            # "no option to select which of my Facebook Pages", then "it just connects, I
            # want to see the available Pages first even if it's just one"). Same
            # stash-and-pick shape as Instagram's direct connect.
            if pages:
                import secrets
                token = secrets.token_urlsafe(24)
                await db["pending_facebook_connections"].insert_one({
                    "token": token,
                    "pages": [
                        {
                            "page_id": p["id"],
                            "page_name": p.get("name") or "Facebook Page",
                            "page_access_token": p.get("access_token"),
                            "profile_picture_url": (
                                p.get("picture", {}).get("data", {}).get("url", "")
                                if isinstance(p.get("picture"), dict) else ""
                            ),
                        }
                        for p in pages if p.get("id") and p.get("access_token")
                    ],
                    "owner": await _ticket_owner(db, intent, "facebook"),
                    "created_at": datetime.utcnow(),
                })
                print(f"[FBDirectOAuth] {len(pages)} Pages — awaiting the owner's pick (token={token})")
                pick_redirect = f"{web_app_url}/workspace/?tab=connections"
                return RedirectResponse(
                    f"{pick_redirect}&connected=facebook_pending&token={urllib.parse.quote(token)}"
                )

            # Exactly one Page: connect it straight away.
            page = pages[0]
            page_id = page["id"]
            page_name = page["name"]
            page_token = page["access_token"]
            profile_pic = page.get("picture", {}).get("data", {}).get("url", "") if isinstance(page.get("picture"), dict) else ""

            now = datetime.now(timezone.utc).isoformat()
            conn_doc = {
                "id": f"fb_{page_id}",
                "user_id": None,               # set by finalize
                "platform": "facebook",
                "connected_via": "facebook_direct_oauth",
                "page_id": page_id,
                "page_access_token": page_token,
                "account_name": page_name,
                "profile_picture_url": profile_pic,
                "connection_status": "pending_user_match",
                "connected_at": now,
                "updated_at": now,
            }
            await db["social_connections"].update_one(
                {"id": f"fb_{page_id}"},
                {"$set": conn_doc},
                upsert=True,
            )
            print(f"[FBDirectOAuth] ✅ Stored page '{page_name}' (page_id={page_id}) pending user match")

            params_out = (
                f"connected=facebook_direct"
                f"&fb_page_id={urllib.parse.quote(page_id)}"
                f"&page_name={urllib.parse.quote(page_name)}"
            )
            return RedirectResponse(f"{base_redirect}&{params_out}")

    except Exception as e:
        print(f"[FBDirectOAuth] ❌ Error: {e}")
        return RedirectResponse(
            f"{base_redirect}&connected=false&error={urllib.parse.quote(str(e))}"
        )


@router.post("/connect/facebook-direct/finalize")
async def facebook_direct_finalize(
    fb_page_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """
    Called by the frontend after the Facebook direct OAuth callback to
    associate the pending connection with the authenticated user and active brand.
    """
    from app.models.brand_account import BrandAccount
    user_id = ctx["user_id"]
    brand_id = ctx["brand_id"]
    is_personal = (not brand_id) or brand_id == BrandAccount.personal_brand_id(user_id)

    update_fields: dict = {"user_id": user_id, "connection_status": "active", "updated_at": datetime.utcnow().isoformat()}
    if not is_personal:
        update_fields["brand_id"] = brand_id

    result = await db["social_connections"].update_one(
        {"id": f"fb_{fb_page_id}"},
        {"$set": update_fields},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Facebook connection not found — try reconnecting")

    return UriResponse.get_single_data_response("facebook_connected", {"fb_page_id": fb_page_id})


@router.get("/connect/facebook-direct/pending/{token}")
async def facebook_direct_pending(token: str, db: AsyncIOMotorDatabase = Depends(get_db_dependency)):
    """The Facebook Pages awaiting the owner's pick, stashed by the callback when the
    Meta login manages more than one Page. Never returns Page tokens."""
    pending = await db["pending_facebook_connections"].find_one({"token": token})
    if not pending:
        return UriResponse.error_response(
            "This connection session has expired — please connect Facebook again.", code=404
        )
    return UriResponse.get_single_data_response("pending_facebook_connection", {
        "token": token,
        "pages": [
            {"page_id": p["page_id"], "page_name": p.get("page_name"),
             "profile_picture_url": p.get("profile_picture_url")}
            for p in pending.get("pages", [])
        ],
    })


@router.post("/connect/facebook-direct/finalize-pending")
async def facebook_direct_finalize_pending(
    body: Dict[str, Any],
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """Connect the Facebook Page(s) the owner picked. Stored active straight away (this
    call is already authenticated), exactly like the single-Page path ends up after
    /finalize. Only the picked Pages are consumed from the session."""
    pending, page_ids = await _facebook_pending_pick(db, body)
    _owner_matches(pending, ctx["user_id"])
    return await _connect_facebook_pages(db, pending, page_ids, ctx["user_id"], ctx["brand_id"])


@router.post("/connect/facebook-direct/finish")
async def facebook_direct_finish(body: Dict[str, Any], db: AsyncIOMotorDatabase = Depends(get_db_dependency)):
    """The same, for a return that landed in a browser with no Uri Social session (see
    Connect tickets): the session's ticket says whose Pages these are."""
    pending, page_ids = await _facebook_pending_pick(db, body)
    owner = pending.get("owner")
    if not owner:
        raise HTTPException(status_code=401, detail="Sign in to Uri Social to finish connecting Facebook.")
    result = await _connect_facebook_pages(db, pending, page_ids, owner["user_id"], owner.get("brand_id"))
    await _link_inbox_quietly(db, owner["user_id"], owner.get("brand_id"))
    return result


async def _facebook_pending_pick(db, body: Dict[str, Any]):
    token = body.get("token")
    page_ids = body.get("page_ids") or ([body["page_id"]] if body.get("page_id") else [])
    if not token or not page_ids:
        raise HTTPException(status_code=400, detail="token and page_ids are required")
    pending = await db["pending_facebook_connections"].find_one({"token": token})
    if not pending:
        raise HTTPException(status_code=404, detail="This connection session has expired — please connect Facebook again.")
    return pending, page_ids


async def _connect_facebook_pages(db, pending: dict, page_ids: list, user_id: str, brand_id: Optional[str]):
    from app.models.brand_account import BrandAccount
    from datetime import timezone

    token = pending["token"]
    by_id = {p["page_id"]: p for p in pending.get("pages", [])}
    chosen = [by_id[i] for i in page_ids if i in by_id]
    if not chosen:
        raise HTTPException(status_code=400, detail="Those Pages weren't part of this connection session.")

    is_personal = (not brand_id) or brand_id == BrandAccount.personal_brand_id(user_id)
    now = datetime.now(timezone.utc).isoformat()

    connected = []
    for p in chosen:
        conn_doc = {
            "id": f"fb_{p['page_id']}",
            "user_id": user_id,
            "platform": "facebook",
            "connected_via": "facebook_direct_oauth",
            "page_id": p["page_id"],
            "page_access_token": p["page_access_token"],
            "account_name": p.get("page_name") or "Facebook Page",
            "profile_picture_url": p.get("profile_picture_url") or "",
            "connection_status": "active",
            "connected_at": now,
            "updated_at": now,
        }
        if not is_personal:
            conn_doc["brand_id"] = brand_id
        await db["social_connections"].update_one({"id": conn_doc["id"]}, {"$set": conn_doc}, upsert=True)
        connected.append({"page_id": p["page_id"], "page_name": conn_doc["account_name"]})

    remaining = [p for p in pending.get("pages", []) if p["page_id"] not in {c["page_id"] for c in connected}]
    if remaining:
        await db["pending_facebook_connections"].update_one({"token": token}, {"$set": {"pages": remaining}})
    else:
        await db["pending_facebook_connections"].delete_one({"token": token})

    return UriResponse.get_single_data_response("facebook_connected", {"connected": connected, "total": len(connected)})


# ── TikTok direct — Content Posting API via FILE_UPLOAD, bypassing Outstand.
# Same 3-endpoint shape as facebook-direct above (initiate/callback/finalize),
# additive alongside the existing Outstand-mediated TikTok connection — see
# tiktok_direct_service.py's module docstring for why this exists now.

@router.get("/connect/tiktok-direct/initiate")
async def tiktok_direct_initiate(source: Optional[str] = Query("settings")):
    """Redirect the user's browser to TikTok's OAuth page to connect their
    TikTok account directly (without Outstand). On completion, TikTok
    redirects to /connect/tiktok-direct/callback."""
    from app.agents.social_media_manager.services.tiktok_direct_service import build_authorize_url

    client_key = settings.TIKTOK_APP_CLIENT_KEY
    if not client_key:
        raise HTTPException(status_code=500, detail="TIKTOK_APP_CLIENT_KEY not configured")

    _base = (settings.PUBLIC_API_URL or settings.URI_GATEWAY_BASE_API_URL).rstrip("/")
    redirect_uri = f"{_base}/social-media/connect/tiktok-direct/callback"

    return RedirectResponse(build_authorize_url(client_key, redirect_uri, source or "settings"))


@router.get("/connect/tiktok-direct/callback")
async def tiktok_direct_callback(
    code: Optional[str] = Query(None),
    state: Optional[str] = Query(None),
    error: Optional[str] = Query(None),
    error_description: Optional[str] = Query(None),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """TikTok OAuth callback for direct connection. Exchanges the auth code
    for access/refresh tokens, fetches the account's display name/avatar,
    stores a pending connection, and redirects back to the workspace."""
    import urllib.parse
    from datetime import timezone, timedelta
    from app.agents.social_media_manager.services.tiktok_direct_service import (
        exchange_code_for_tokens,
        fetch_user_info,
    )

    web_app_url = settings.WEB_APP_URL.strip("'\"")
    base_redirect = f"{web_app_url}/workspace/?tab=connections"

    if error:
        msg = urllib.parse.quote(error_description or error)
        return RedirectResponse(f"{base_redirect}&connected=false&error={msg}")

    if not code:
        return RedirectResponse(f"{base_redirect}&connected=false&error=missing_code")

    _base = (settings.PUBLIC_API_URL or settings.URI_GATEWAY_BASE_API_URL).rstrip("/")
    redirect_uri = f"{_base}/social-media/connect/tiktok-direct/callback"

    try:
        tokens = await exchange_code_for_tokens(code, redirect_uri)
        access_token = tokens["access_token"]
        open_id = tokens.get("open_id", "")

        user_info = await fetch_user_info(access_token)
        display_name = user_info.get("display_name", "")
        avatar_url = user_info.get("avatar_url", "")

        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(seconds=int(tokens.get("expires_in", 7200)))
        refresh_expires_in = tokens.get("refresh_expires_in")
        conn_doc = {
            "id": f"tt_{open_id}",
            "user_id": None,               # set by finalize
            "platform": "tiktok",
            "connected_via": "tiktok_direct_oauth",
            "open_id": open_id,
            "access_token": access_token,
            "refresh_token": tokens.get("refresh_token", ""),
            "token_expires_at": expires_at.isoformat(),
            **({"refresh_token_expires_at": (now + timedelta(seconds=int(refresh_expires_in))).isoformat()}
               if refresh_expires_in is not None else {}),
            "account_name": display_name,
            "profile_picture_url": avatar_url,
            # What the user actually ticked on TikTok's consent screen — they can untick scopes.
            "granted_scopes": tokens.get("scope", ""),
            "connection_status": "pending_user_match",
            "connected_at": now.isoformat(),
            "updated_at": now.isoformat(),
        }
        await db["social_connections"].update_one(
            {"id": f"tt_{open_id}"},
            # Connecting again is the fix for a connection flagged as needing a reconnect.
            {"$set": conn_doc, "$unset": {"needs_reconnect": "", "reconnect_reason": "", "needs_reconnect_since": ""}},
            upsert=True,
        )
        print(f"[TikTokDirectOAuth] ✅ Stored account '{display_name}' (open_id={open_id}) pending user match")

        params_out = (
            f"connected=tiktok_direct"
            f"&tt_open_id={urllib.parse.quote(open_id)}"
            f"&account_name={urllib.parse.quote(display_name)}"
        )
        return RedirectResponse(f"{base_redirect}&{params_out}")

    except Exception as e:
        print(f"[TikTokDirectOAuth] ❌ Error: {e}")
        return RedirectResponse(
            f"{base_redirect}&connected=false&error={urllib.parse.quote(str(e))}"
        )


@router.post("/connect/tiktok-direct/finalize")
async def tiktok_direct_finalize(
    tt_open_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_active_brand_context),
):
    """Called by the frontend after the TikTok direct OAuth callback to
    associate the pending connection with the authenticated user and active
    brand — same shape as facebook_direct_finalize above."""
    from app.models.brand_account import BrandAccount
    user_id = ctx["user_id"]
    brand_id = ctx["brand_id"]
    is_personal = (not brand_id) or brand_id == BrandAccount.personal_brand_id(user_id)

    update_fields: dict = {"user_id": user_id, "connection_status": "active", "updated_at": datetime.utcnow().isoformat()}
    if not is_personal:
        update_fields["brand_id"] = brand_id

    result = await db["social_connections"].update_one(
        {"id": f"tt_{tt_open_id}"},
        {"$set": update_fields},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="TikTok connection not found — try reconnecting")

    return UriResponse.get_single_data_response("tiktok_connected", {"tt_open_id": tt_open_id})


# ── Facebook Login for Business — the "hybrid page grant" (Ibukun's engineering
# work-split item 2.3). Same OAuth shape as facebook-direct above, but requests
# advertising permissions and — once URI's Business Manager id is configured —
# grants that Business Manager ADVERTISE-only access to the page via
# MetaAdsService.share_page_with_business_manager(). Never claims/transfers the
# page (that's POST /{business_id}/owned_pages, deliberately not used here).

@router.get("/connect/facebook-ads/initiate")
async def facebook_ads_initiate(
    source: Optional[str] = Query("settings"),
    rerequest: int = Query(0),
    intent: Optional[str] = Query(None),
):
    """Redirect to Facebook's OAuth page requesting advertising-scoped permissions
    for a Page, on top of the standard page-management scopes."""
    import urllib.parse

    app_id = settings.META_APP_ID
    if not app_id:
        raise HTTPException(status_code=500, detail="META_APP_ID not configured")

    _base = (settings.PUBLIC_API_URL or settings.URI_GATEWAY_BASE_API_URL).rstrip("/")
    redirect_uri = f"{_base}/social-media/connect/facebook-ads/callback"

    scopes = [
        "pages_show_list",
        "pages_read_engagement",
        "business_management",
        "ads_management",
        "pages_manage_ads",
    ]
    params = {
        "client_id": app_id,
        "redirect_uri": redirect_uri,
        "scope": ",".join(scopes),
        "response_type": "code",
        "state": _state_with_ticket(source or "settings", intent),
    }
    # auth_type=rerequest re-prompts ONLY the permissions the person previously
    # DECLINED. It does not force every requested permission to re-display, so
    # for someone who already granted the whole set there is nothing left to
    # re-request and Facebook renders a completely EMPTY dialog — the flow
    # dead-ends on a blank facebook.com page with no error and no code.
    # Live-confirmed 2026-09-09 on an app administrator holding all five scopes.
    #
    # So the first dialog never sends it: when everything is already granted,
    # Facebook redirects straight back with a code (exactly what we want), and
    # when something is missing it prompts for the missing ones normally. The
    # callback then verifies the grant against REQUIRED_ADS_SCOPES and only comes
    # back through here with rerequest=1 if a required scope really is missing —
    # which is the one case rerequest is actually needed for and can render.
    if rerequest:
        params["auth_type"] = "rerequest"
    auth_url = f"https://www.facebook.com/{settings.FACEBOOK_API_VERSION}/dialog/oauth?" + urllib.parse.urlencode(params)
    return RedirectResponse(auth_url)


async def _connect_ads_page(db, page: dict, long_token: str) -> dict:
    """Ask Meta for Uri's two grants on the chosen Page and store the pending ads connection.

    1. Share the Page with Uri's Business Manager (ADVERTISE), from the Page side.
    2. Give Uri's ads system user ADVERTISE on it (works once 1 holds).
    When Meta refuses both — typically because the Page belongs to a Business portfolio, where
    only the portfolio can add a partner, so even the Page's owner gets "(#200) Permissions
    error" — Uri's Business Manager sends the Page a partner request instead, which the owner
    approves in Meta Business Suite. The launch check retries 2 until that approval lands."""
    from datetime import timezone
    from app.services.MetaAdsService import (
        BusinessManagerNotConfigured,
        SystemUserNotConfigured,
        assign_page_to_system_user,
        request_page_access,
        share_page_with_business_manager,
    )

    page_id = page["id"]
    page_name = page["name"]
    page_token = page["access_token"]
    pic = page.get("picture")
    profile_pic = (pic.get("data") or {}).get("url", "") if isinstance(pic, dict) else (pic or "")

    business_manager_shared = False
    system_user_assigned = False
    business_manager_error = None
    try:
        await share_page_with_business_manager(page_id, page_token)
        business_manager_shared = True
        print(f"[FBAdsOAuth] ✅ Granted URI Business Manager ADVERTISE access to page {page_id}")

        # Sharing with the business is not enough on its own: a system user
        # does NOT inherit Page access from the business it belongs to, so
        # ad-creative creation fails with "Missing Page permission ...
        # Advertiser role or higher" even though the business holds
        # PROFILE_PLUS_ADVERTISE. Live-confirmed 2026-08-31. Without this the
        # only alternative is an admin assigning every client Page by hand.
    except BusinessManagerNotConfigured:
        print(f"[FBAdsOAuth] ⚠️ META_BUSINESS_MANAGER_ID not set — page {page_id} token stored, BM share deferred")
    except Exception as e:
        business_manager_error = str(e)
        print(f"[FBAdsOAuth] ❌ Business Manager share failed for page {page_id}: {e}")

    # Attempted whether or not the share above succeeded. The two grants are
    # independent — a system user does NOT inherit Page access from the
    # business it belongs to — and nesting this inside the success branch meant
    # a Page whose share Meta refused ("(#200) Permissions error", seen in prod
    # on repeat attempts) never even tried the grant that ad creatives actually
    # need. Trying costs one call and can only improve the outcome.
    try:
        await assign_page_to_system_user(page_id, page_token)
        system_user_assigned = True
        print(f"[FBAdsOAuth] ✅ Assigned ads system user to page {page_id}")
    except SystemUserNotConfigured:
        business_manager_error = business_manager_error or (
            "META_ADS_SYSTEM_USER_ID not set — ads cannot run from this Page yet."
        )
        print(f"[FBAdsOAuth] ⚠️ system user not configured — page {page_id} not assignable")
    except Exception as e:
        # Recorded, never swallowed: a launch from this Page fails until it is
        # resolved, and the stored error is what the client is finally shown.
        business_manager_error = business_manager_error or f"system-user assignment: {e}"
        print(f"[FBAdsOAuth] ⚠️ system-user assignment failed for {page_id}: {e}")

    access_request_status = None
    access_request_error = None
    if (not business_manager_shared and not system_user_assigned
            and "duplicated asset" not in (business_manager_error or "")):
        try:
            res = await request_page_access(page_id)
            access_request_status = str(res.get("access_status") or "PENDING").upper()
            print(f"[FBAdsOAuth] 📨 Partner request sent to page {page_id}: {access_request_status}")
        except Exception as e:
            access_request_error = str(e)[:300]
            print(f"[FBAdsOAuth] ⚠️ partner request to page {page_id} failed: {e}")

    now = datetime.now(timezone.utc).isoformat()
    conn_doc = {
        "id": f"fbads_{page_id}",
        "user_id": None,               # set by finalize
        "platform": "facebook_ads",
        "connected_via": "facebook_ads_oauth",
        "page_id": page_id,
        "page_access_token": page_token,
        # The USER-level long-lived token, kept separately from page_access_token —
        # GET /me/permissions (the only way to read back which scopes were actually
        # granted) only returns meaningful data for a user token; a Page token there
        # comes back empty every time, which is exactly what silently broke the
        # daily health check and the live pre-flight check before this was added.
        "user_access_token": long_token,
        "account_name": page_name,
        "profile_picture_url": profile_pic,
        "connection_status": "pending_user_match",
        "business_manager_shared": business_manager_shared,
        # Recorded separately: the system-user grant is what ad-creative
        # creation actually needs, and it can succeed on a Page whose
        # Business-Manager share Meta refused.
        "system_user_assigned": system_user_assigned,
        "business_manager_error": business_manager_error,
        # Uri's partner request to the Page, approved by the owner in Meta Business Suite:
        # PENDING until they do; None when it wasn't needed.
        "access_request_status": access_request_status,
        "access_request_error": access_request_error,
        "access_request_at": now if access_request_status else None,
        "connected_at": now,
        "updated_at": now,
    }
    await db["social_connections"].update_one(
        {"id": f"fbads_{page_id}"},
        {"$set": conn_doc},
        upsert=True,
    )
    print(f"[FBAdsOAuth] ✅ Stored ads-scoped page '{page_name}' (page_id={page_id}) pending user match")
    return {"page_id": page_id, "page_name": page_name}


@router.get("/connect/facebook-ads/callback")
async def facebook_ads_callback(
    code: Optional[str] = Query(None),
    state: Optional[str] = Query(None),
    error: Optional[str] = Query(None),
    error_reason: Optional[str] = Query(None),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """Exchanges the auth code for an ads-scoped Page token, stores the pending
    connection, and — if URI's Business Manager id is configured — requests
    ADVERTISE-only access to the page for it."""
    import urllib.parse
    import httpx

    web_app_url = settings.WEB_APP_URL.strip("'\"")
    base_redirect = f"{web_app_url}/workspace/?tab=connections"
    # The ticket goes last in the state ("settings|rr~<ticket>"), so it comes off first.
    state, intent = _split_ticket(state)

    if error:
        msg = urllib.parse.quote(error_reason or error)
        return RedirectResponse(f"{base_redirect}&connected=false&error={msg}")

    if not code:
        return RedirectResponse(f"{base_redirect}&connected=false&error=missing_code")

    _base = (settings.PUBLIC_API_URL or settings.URI_GATEWAY_BASE_API_URL).rstrip("/")
    redirect_uri = f"{_base}/social-media/connect/facebook-ads/callback"
    app_id = settings.META_APP_ID
    app_secret = settings.META_APP_SECRET
    graph_base = f"https://graph.facebook.com/{settings.FACEBOOK_API_VERSION}"

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            token_resp = await client.get(
                f"{graph_base}/oauth/access_token",
                params={
                    "client_id": app_id,
                    "client_secret": app_secret,
                    "redirect_uri": redirect_uri,
                    "code": code,
                },
            )
            token_data = token_resp.json()
            if "error" in token_data:
                raise ValueError(f"Token exchange error: {token_data['error'].get('message')}")
            short_token = token_data["access_token"]

            ll_resp = await client.get(
                f"{graph_base}/oauth/access_token",
                params={
                    "grant_type": "fb_exchange_token",
                    "client_id": app_id,
                    "client_secret": app_secret,
                    "fb_exchange_token": short_token,
                },
            )
            ll_data = ll_resp.json()
            long_token = ll_data.get("access_token", short_token)

            # Facebook's dialog can hand back a SUBSET of the requested scopes: a
            # permission declined on any past login for this app is silently reused
            # without being shown again. auth_type=rerequest is what re-prompts
            # those, but it can only be used here — sending it on the FIRST dialog
            # renders an empty page for anyone who already granted everything
            # (nothing left to re-request), which is what dead-ended the connect
            # flow on a blank facebook.com page.
            #
            # So verify the actual grant and bounce back through the dialog with
            # rerequest ONLY when a required scope is genuinely missing. `state`
            # carries a one-shot marker so a permanent decline can't loop.
            from app.agents.jane_ads.ads_connection import REQUIRED_ADS_SCOPES

            already_rerequested = (state or "").endswith("|rr")
            source = (state or "settings").removesuffix("|rr") or "settings"

            perms_resp = await client.get(
                f"{graph_base}/me/permissions", params={"access_token": long_token}
            )
            granted = {
                row.get("permission")
                for row in (perms_resp.json().get("data") or [])
                if row.get("status") == "granted"
            }
            missing = REQUIRED_ADS_SCOPES - granted
            if missing and not already_rerequested:
                initiate = (
                    f"{_base}/social-media/connect/facebook-ads/initiate"
                    f"?source={urllib.parse.quote(source + '|rr')}&rerequest=1"
                    + (f"&intent={urllib.parse.quote(intent)}" if intent else "")
                )
                print(f"[FBAdsOAuth] ⚠️ missing scopes {sorted(missing)} — re-requesting")
                return RedirectResponse(initiate)
            if missing:
                err_msg = urllib.parse.quote(
                    "Facebook did not grant: "
                    + ", ".join(sorted(missing))
                    + ". Please approve every permission on the Facebook screen."
                )
                return RedirectResponse(f"{base_redirect}&connected=false&error={err_msg}")

            pages_resp = await client.get(
                f"{graph_base}/me/accounts",
                params={"access_token": long_token, "fields": "id,name,access_token,picture,tasks"},
            )
            pages_data = pages_resp.json()
            pages = pages_data.get("data", [])

            if not pages:
                err_msg = urllib.parse.quote("No Facebook Pages found. You need a Facebook Page to connect.")
                return RedirectResponse(f"{base_redirect}&connected=false&error={err_msg}")

            # Prefer the Pages the person has full control of (MANAGE + ADVERTISE): taking the
            # first one Facebook listed connected Pages they couldn't advertise from. One such
            # Page is connected straight away; several (or none reported) and they choose.
            from app.agents.jane_ads.ads_connection import page_choices
            candidates = page_choices(pages)
            if len(candidates) > 1:
                import secrets
                token = secrets.token_urlsafe(24)
                await db["pending_fb_ads_pages"].insert_one({
                    "token": token,
                    "pages": [{"id": p["id"], "name": p.get("name", ""), "access_token": p.get("access_token", ""),
                               "picture": ((p.get("picture") or {}).get("data") or {}).get("url", "")
                               if isinstance(p.get("picture"), dict) else ""} for p in candidates],
                    "long_token": long_token,
                    "owner": await _ticket_owner(db, intent, "facebook_ads"),
                    "created_at": datetime.utcnow(),
                })
                return RedirectResponse(f"{base_redirect}&connected=facebook_ads_pick&token={urllib.parse.quote(token)}")

            chosen = await _connect_ads_page(db, candidates[0], long_token)
            page_id, page_name = chosen["page_id"], chosen["page_name"]
            # With a ticket the connection is finished now, for its owner: the return may
            # land in a browser with no Uri Social session to call /finalize from.
            owner = await _ticket_owner(db, intent, "facebook_ads")
            if owner:
                await _finalize_ads_connection(db, page_id, owner["user_id"], owner.get("brand_id"))

            params_out = (
                f"connected=facebook_ads"
                f"&fb_page_id={urllib.parse.quote(page_id)}"
                f"&page_name={urllib.parse.quote(page_name)}"
                + ("&finished=1" if owner else "")
            )
            return RedirectResponse(f"{base_redirect}&{params_out}")

    except Exception as e:
        print(f"[FBAdsOAuth] ❌ Error: {e}")
        return RedirectResponse(
            f"{base_redirect}&connected=false&error={urllib.parse.quote(str(e))}"
        )


PENDING_ADS_PAGES_MAX_AGE_SECONDS = 3600


async def _pending_ads_pages(db, token: str) -> dict:
    pending = await db["pending_fb_ads_pages"].find_one({"token": token})
    if not pending or (datetime.utcnow() - pending["created_at"]).total_seconds() > PENDING_ADS_PAGES_MAX_AGE_SECONDS:
        raise HTTPException(status_code=404, detail="That Facebook sign-in has expired. Please connect again.")
    return pending


@router.get("/connect/facebook-ads/pending/{token}")
async def facebook_ads_pending_pages(
    token: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_active_brand_context),
):
    """The Pages to choose from after signing in with Facebook for ads (never their tokens)."""
    pending = await _pending_ads_pages(db, token)
    return {"pages": [{"id": p["id"], "name": p["name"], "picture": p.get("picture", "")} for p in pending["pages"]]}


class FacebookAdsPickBody(BaseModel):
    token: str
    page_id: str


@router.post("/connect/facebook-ads/pick")
async def facebook_ads_pick_page(
    body: FacebookAdsPickBody,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_active_brand_context),
):
    """Connect the Page the person chose; the app then finalizes it like a single-Page connect."""
    pending = await _pending_ads_pages(db, body.token)
    _owner_matches(pending, ctx.get("user_id"))
    page = next((p for p in pending["pages"] if p["id"] == body.page_id), None)
    if not page:
        raise HTTPException(status_code=400, detail="That Page wasn't one of the choices.")
    chosen = await _connect_ads_page(db, page, pending["long_token"])
    await db["pending_fb_ads_pages"].delete_one({"token": body.token})
    return {"fb_page_id": chosen["page_id"], "page_name": chosen["page_name"]}


@router.get("/connect/facebook-ads/choices/{token}")
async def facebook_ads_choices(token: str, db: AsyncIOMotorDatabase = Depends(get_db_dependency)):
    """The Pages to choose from, for a return with no Uri Social session (see Connect
    tickets). Only for a sign-in that carried a ticket; never the tokens."""
    pending = await _pending_ads_pages(db, token)
    if not pending.get("owner"):
        raise HTTPException(status_code=401, detail="Sign in to Uri Social to finish connecting Facebook.")
    return {"pages": [{"id": p["id"], "name": p["name"], "picture": p.get("picture", "")} for p in pending["pages"]]}


@router.post("/connect/facebook-ads/finish")
async def facebook_ads_finish(body: FacebookAdsPickBody, db: AsyncIOMotorDatabase = Depends(get_db_dependency)):
    """Pick and finalize in one step for a return with no session; the ticket says whose it is."""
    pending = await _pending_ads_pages(db, body.token)
    owner = pending.get("owner")
    if not owner:
        raise HTTPException(status_code=401, detail="Sign in to Uri Social to finish connecting Facebook.")
    page = next((p for p in pending["pages"] if p["id"] == body.page_id), None)
    if not page:
        raise HTTPException(status_code=400, detail="That Page wasn't one of the choices.")
    chosen = await _connect_ads_page(db, page, pending["long_token"])
    await db["pending_fb_ads_pages"].delete_one({"token": body.token})
    await _finalize_ads_connection(db, chosen["page_id"], owner["user_id"], owner.get("brand_id"))
    return {"fb_page_id": chosen["page_id"], "page_name": chosen["page_name"]}


@router.post("/connect/facebook-ads/finalize")
async def facebook_ads_finalize(
    fb_page_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_active_brand_context),
):
    """Associates the pending ads-scoped connection with the authenticated user
    and active brand — same pattern as /connect/facebook-direct/finalize."""
    await _finalize_ads_connection(db, fb_page_id, ctx["user_id"], ctx["brand_id"])
    return UriResponse.get_single_data_response("facebook_ads_connected", {"fb_page_id": fb_page_id})


async def _finalize_ads_connection(db, fb_page_id: str, user_id: str, brand_id: Optional[str]) -> None:
    from app.models.brand_account import BrandAccount
    is_personal = (not brand_id) or brand_id == BrandAccount.personal_brand_id(user_id)

    update_fields: dict = {
        "user_id": user_id, "connection_status": "active", "updated_at": datetime.utcnow().isoformat(),
        # A fresh reconnect means the token is good again — clear the daily
        # health-check job's one-time notice flag so a FUTURE expiry gets
        # re-announced instead of being silently swallowed by the old flag.
        "token_expired_notified": False,
    }
    if not is_personal:
        update_fields["brand_id"] = brand_id

    # A personal brand's ads connection is a single slot, not a growing list — before
    # this reconnect, personal-brand connections were never tagged with brand_id (see
    # above), so get_ads_connection's lookup matches EVERY page this user_id ever
    # connected and just takes whichever has the newest connected_at. Reconnecting a
    # DIFFERENT page silently lost to an older-but-still-"active" one that happened to
    # have already been reconnected more recently — live-confirmed: a user connected
    # "Living the truth" then, days later, reconnected a different page for unrelated
    # testing, and every ad kept using the unrelated page because it was newer, with no
    # way to tell from the data which page was actually meant to be in use. Retiring
    # every other active connection in this same scope on every finalize makes "active"
    # mean what it says: exactly one connection per (personal user | agency brand).
    supersede_scope = (
        {"user_id": user_id} if is_personal else {"brand_id": brand_id}
    )
    await db["social_connections"].update_many(
        {"platform": "facebook_ads", "connection_status": "active",
         "id": {"$ne": f"fbads_{fb_page_id}"}, **supersede_scope},
        {"$set": {"connection_status": "superseded", "updated_at": datetime.utcnow().isoformat()}},
    )

    result = await db["social_connections"].update_one(
        {"id": f"fbads_{fb_page_id}"},
        {"$set": update_fields},
    )
    if result.matched_count > 0:
        # Any campaigns paused by the health-check job on the OLD token can now
        # resume on their own next campaign-list load — clear the pause flag so
        # the user isn't stuck manually re-activating each one after fixing the
        # connection that broke them.
        await db["jane_ads_meta_campaigns"].update_many(
            {"brand_id": brand_id, "paused_for_token_health": True},
            {"$set": {"paused_for_token_health": False}},
        )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Facebook ads connection not found — try reconnecting")


@router.get("/connect/instagram-direct/initiate")
async def instagram_direct_initiate(source: Optional[str] = Query("settings"), intent: Optional[str] = Query(None)):
    """
    Redirect the user's browser to Facebook's OAuth page to connect Instagram
    via the Instagram API with Facebook Login. On completion, Facebook redirects to
    /connect/instagram-direct/callback where we retrieve the linked Instagram
    Business Account from the user's Facebook Pages.
    """
    app_id = settings.META_APP_ID
    if not app_id:
        raise HTTPException(status_code=500, detail="META_APP_ID not configured")

    _base = (settings.PUBLIC_API_URL or settings.URI_GATEWAY_BASE_API_URL).rstrip("/")
    redirect_uri = f"{_base}/social-media/connect/instagram-direct/callback"

    scopes = [
        "instagram_basic",
        "pages_show_list",
        "pages_read_engagement",
        "instagram_manage_insights",
        "instagram_content_publish",
        # Unified Inbox. pages_manage_metadata authorises subscribing the Page to
        # the app, which is what makes Meta deliver anything at all; without the
        # messaging scopes Meta refuses the whole subscription, comments included.
        "instagram_manage_messages",
        "instagram_manage_comments",
        "pages_messaging",
        "pages_manage_engagement",
        "pages_manage_metadata",
    ]
    extra = {
        # Live-reported 2026-09-21: on mobile Chrome (not an embedded/in-app
        # browser), some users never reach our redirect_uri at all — this dialog
        # is Facebook's own (Instagram uses Facebook Login), so it's exposed to
        # the same known mobile behavior: when the Facebook app is installed, the
        # OS can intercept the navigation as an App Link and hand off to the
        # native app instead of rendering the web dialog, landing the user on
        # their normal Facebook feed with no consent screen and no return trip to
        # us. `display=page` explicitly requests the full-page WEB dialog — the
        # correct mode for a server-side redirect flow like this one — instead of
        # leaving Facebook/the OS to auto-detect, which is what invites the
        # native-app handoff. NOT yet confirmed against a live affected device.
        "display": "page",
    }
    return RedirectResponse(build_meta_authorize_url(
        app_id, redirect_uri, scopes, _state_with_ticket(source or "settings", intent), "v20.0", extra))


@router.get("/connect/instagram-direct/callback")
async def instagram_direct_callback(
    code: Optional[str] = Query(None),
    state: Optional[str] = Query(None),
    error: Optional[str] = Query(None),
    error_reason: Optional[str] = Query(None),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """
    Facebook OAuth callback for Instagram connection.
    Exchanges the auth code for a Facebook user token, retrieves the user's
    Facebook Pages, finds the Instagram Business Account linked to each page,
    and stores the connection as connected_via=instagram_direct_oauth.
    No JWT required — the user arrives here via browser redirect from Facebook.
    """
    import urllib.parse
    import httpx
    from datetime import timezone

    web_app_url = settings.WEB_APP_URL.strip("'\"")
    # Always redirect to the workspace connections tab — that is where
    # the finalizeInstagramDirect handler lives. /settings/social-accounts
    # does not exist as a route so the finalize call would never fire there.
    state, intent = _split_ticket(state)
    base_redirect = f"{web_app_url}/workspace/?tab=connections"
    if state == "inbox":  # started from the inbox, which finishes the connection itself
        base_redirect = f"{web_app_url}/workspace/?tab=messages&view=connections"

    if error:
        msg = urllib.parse.quote(error_reason or error)
        return RedirectResponse(f"{base_redirect}&connected=false&error={msg}")

    if not code:
        return RedirectResponse(f"{base_redirect}&connected=false&error=missing_code")

    _base = (settings.PUBLIC_API_URL or settings.URI_GATEWAY_BASE_API_URL).rstrip("/")
    redirect_uri = f"{_base}/social-media/connect/instagram-direct/callback"
    app_id = settings.META_APP_ID
    app_secret = settings.META_APP_SECRET

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            # Step 1: exchange code → short-lived Facebook user access token
            token_resp = await client.post(
                "https://graph.facebook.com/v20.0/oauth/access_token",
                data={
                    "client_id": app_id,
                    "client_secret": app_secret,
                    "redirect_uri": redirect_uri,
                    "code": code,
                },
            )
            token_data = token_resp.json()
            print(f"[IGDirectOAuth] short-lived token response: {token_data}")
            if "error" in token_data:
                err = token_data["error"].get("message", "token exchange failed")
                return RedirectResponse(f"{base_redirect}&connected=false&error={urllib.parse.quote(err)}")
            short_token = token_data.get("access_token")

            # Step 2: exchange short-lived → long-lived user token (60 days)
            ll_resp = await client.get(
                "https://graph.facebook.com/v20.0/oauth/access_token",
                params={
                    "grant_type": "fb_exchange_token",
                    "client_id": app_id,
                    "client_secret": app_secret,
                    "fb_exchange_token": short_token,
                },
            )
            ll_data = ll_resp.json()
            print(f"[IGDirectOAuth] long-lived token response: {ll_data}")
            long_token = ll_data.get("access_token", short_token)

            # Step 3: get the user's Facebook Pages (each has a page access token)
            pages_resp = await client.get(
                "https://graph.facebook.com/v20.0/me/accounts",
                params={"access_token": long_token},
            )
            pages_data = pages_resp.json()
            print(f"[IGDirectOAuth] pages: {pages_data}")
            pages = pages_data.get("data", [])
            if not pages:
                err_msg = "No Facebook Pages found. Link your Instagram Business Account to a Facebook Page first."
                return RedirectResponse(f"{base_redirect}&connected=false&error={urllib.parse.quote(err_msg)}")

            # Step 4: find every Instagram Business Account linked to any of the
            # user's Facebook Pages — not just the first one. A user managing
            # several Pages, each with its own linked Instagram account, gets to
            # choose which one to connect instead of silently getting whichever
            # Page happened to come first in Meta's response.
            candidates = []
            for page in pages:
                pid = page["id"]
                ptok = page.get("access_token", long_token)
                ig_resp = await client.get(
                    f"https://graph.facebook.com/v20.0/{pid}",
                    params={"fields": "instagram_business_account,name", "access_token": ptok},
                )
                ig_data = ig_resp.json()
                ig_account = ig_data.get("instagram_business_account")
                if not ig_account:
                    continue
                ig_user_id = str(ig_account["id"])
                # Step 5: fetch Instagram profile for this candidate
                profile_resp = await client.get(
                    f"https://graph.facebook.com/v20.0/{ig_user_id}",
                    params={"fields": "id,username,name,profile_picture_url", "access_token": long_token},
                )
                profile = profile_resp.json()
                print(f"[IGDirectOAuth] ig profile for page {pid}: {profile}")
                candidates.append({
                    "ig_user_id": ig_user_id,
                    "page_id": pid,
                    "page_name": ig_data.get("name") or page.get("name"),
                    "username": profile.get("username", ig_user_id),
                    "profile_picture_url": profile.get("profile_picture_url"),
                    # Store the user's long-lived token instead of the page token —
                    # it carries instagram_content_publish permission.
                    "page_access_token": long_token,
                })

            if not candidates:
                err_msg = "No Instagram Business Account found linked to your Facebook Pages."
                return RedirectResponse(f"{base_redirect}&connected=false&error={urllib.parse.quote(err_msg)}")

        now = datetime.now(timezone.utc).isoformat()

        # Exactly one candidate — nothing to choose between, connect it directly
        # exactly as before (unchanged behaviour for the common case).
        if len(candidates) == 1:
            c = candidates[0]
            conn_doc = {
                "id": c["ig_user_id"],
                "user_id": None,  # matched when user calls /connections after redirect
                "platform": "instagram",
                "connected_via": "instagram_direct_oauth",
                "ig_user_id": c["ig_user_id"],
                "page_id": c["page_id"],
                "page_access_token": c["page_access_token"],
                "username": c["username"],
                "account_name": c["username"],
                "profile_picture_url": c["profile_picture_url"],
                "connection_status": "pending_user_match",
                "connected_at": now,
                "updated_at": now,
            }
            owner = await _ticket_owner(db, intent, "instagram")
            update: dict = {"$set": conn_doc}
            if owner:
                # The ticket says whose account this is, so it is connected now — the return
                # page may have no session to call /finalize with.
                from app.models.brand_account import BrandAccount
                o_brand = owner.get("brand_id")
                conn_doc.update({"user_id": owner["user_id"], "connection_status": "active"})
                if o_brand and o_brand != BrandAccount.personal_brand_id(owner["user_id"]):
                    conn_doc["brand_id"] = o_brand
                else:
                    update["$unset"] = {"brand_id": ""}
            await db["social_connections"].update_one(
                {"id": c["ig_user_id"]}, update, upsert=True,
            )
            if owner:
                await _link_inbox_quietly(db, owner["user_id"], owner.get("brand_id"))
            print(f"[IGDirectOAuth] ✅ Stored @{c['username']} (ig_user_id={c['ig_user_id']}) "
                  f"{'for its owner' if owner else 'pending user match'}")
            params_out = (
                f"connected=instagram_direct"
                f"&ig_user_id={urllib.parse.quote(c['ig_user_id'])}"
                f"&username={urllib.parse.quote(c['username'])}"
                + ("&finished=1" if owner else "")
            )
            return RedirectResponse(f"{base_redirect}&{params_out}")

        # Multiple candidates — stash them and let the user pick, same idea as
        # the Outstand picker but self-contained (no Outstand involved here).
        import secrets
        token = secrets.token_urlsafe(24)
        await db["pending_instagram_connections"].insert_one({
            "token": token,
            "candidates": candidates,
            "owner": await _ticket_owner(db, intent, "instagram"),
            "created_at": datetime.utcnow(),
        })
        print(f"[IGDirectOAuth] {len(candidates)} Instagram candidates — awaiting user pick (token={token})")
        params_out = f"connected=instagram_pending&token={urllib.parse.quote(token)}"
        return RedirectResponse(f"{base_redirect}&{params_out}")

    except Exception as e:
        print(f"[IGDirectOAuth] ❌ Error: {e}")
        return RedirectResponse(
            f"{base_redirect}&connected=false&error={urllib.parse.quote(str(e))}"
        )


@router.post("/connect/instagram-direct/finalize")
async def instagram_direct_finalize(
    ig_user_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """
    Called by the frontend after the Instagram direct OAuth callback to
    associate the pending connection with the authenticated user and active brand.
    """
    from app.models.brand_account import BrandAccount
    user_id = ctx["user_id"]
    brand_id = ctx["brand_id"]
    is_personal = (not brand_id) or brand_id == BrandAccount.personal_brand_id(user_id)

    update_fields: dict = {"user_id": user_id, "connection_status": "active", "updated_at": datetime.utcnow().isoformat()}
    update: dict = {"$set": update_fields}
    if is_personal:
        update["$unset"] = {"brand_id": ""}
    else:
        update_fields["brand_id"] = brand_id

    # The callback stores the fresh connection under id=ig_user_id. Matching on
    # ig_user_id alone could land on an older record of the same account (another
    # brand, a dead token) and leave the fresh one pending, so the inbox never saw it.
    result = await db["social_connections"].update_one({"id": ig_user_id}, update)
    if result.matched_count == 0:
        result = await db["social_connections"].update_one({"ig_user_id": ig_user_id}, update)
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Instagram connection not found — try reconnecting")

    return UriResponse.get_single_data_response("instagram_connected", {"ig_user_id": ig_user_id})


@router.get("/connect/instagram-direct/pending/{token}")
async def instagram_direct_pending(token: str, db: AsyncIOMotorDatabase = Depends(get_db_dependency)):
    """
    Returns the Instagram account candidates awaiting a user pick, stashed by
    the callback when more than one Facebook Page had a linked Instagram
    Business Account. No JWT required — reachable right after the OAuth
    redirect, same as the Outstand pending-connection endpoint.
    """
    pending = await db["pending_instagram_connections"].find_one({"token": token})
    if not pending:
        return UriResponse.error_response(
            "This connection session has expired — please reconnect Instagram.", code=404
        )
    return UriResponse.get_single_data_response("pending_instagram_connection", {
        "token": token,
        "candidates": [
            {
                "ig_user_id": c["ig_user_id"],
                "page_name": c.get("page_name"),
                "username": c.get("username"),
                "profile_picture_url": c.get("profile_picture_url"),
            }
            for c in pending.get("candidates", [])
        ],
    })


@router.post("/connect/instagram-direct/finalize-pending")
async def instagram_direct_finalize_pending(
    body: Dict[str, Any],
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """
    Called once the user picks which Instagram account(s) to connect from the
    picker — one or several, mirroring Facebook's own multi-page picker.
    Stores each chosen candidate directly as active (unlike the
    single-candidate path, this call is already authenticated, so there's no
    separate pending_user_match step needed). The pending session is only
    consumed once, after every requested account is processed, so picking
    fewer than all the candidates in one call doesn't burn the others.
    """
    pending, ig_user_ids = await _instagram_pending_pick(db, body)
    _owner_matches(pending, ctx["user_id"])
    return await _connect_instagram_accounts(db, pending, ig_user_ids, ctx["user_id"], ctx["brand_id"])


@router.post("/connect/instagram-direct/finish")
async def instagram_direct_finish(body: Dict[str, Any], db: AsyncIOMotorDatabase = Depends(get_db_dependency)):
    """The same, for a return with no Uri Social session (see Connect tickets)."""
    pending, ig_user_ids = await _instagram_pending_pick(db, body)
    owner = pending.get("owner")
    if not owner:
        raise HTTPException(status_code=401, detail="Sign in to Uri Social to finish connecting Instagram.")
    result = await _connect_instagram_accounts(db, pending, ig_user_ids, owner["user_id"], owner.get("brand_id"))
    await _link_inbox_quietly(db, owner["user_id"], owner.get("brand_id"))
    return result


async def _instagram_pending_pick(db, body: Dict[str, Any]):
    token = body.get("token")
    ig_user_ids = body.get("ig_user_ids")
    if ig_user_ids is None:
        single = body.get("ig_user_id")
        ig_user_ids = [single] if single else []
    if not token or not ig_user_ids:
        raise HTTPException(status_code=400, detail="token and ig_user_ids are required")
    pending = await db["pending_instagram_connections"].find_one({"token": token})
    if not pending:
        raise HTTPException(status_code=404, detail="This connection session has expired — please reconnect Instagram.")
    return pending, ig_user_ids


async def _connect_instagram_accounts(db, pending: dict, ig_user_ids: list, user_id: str, brand_id: Optional[str]):
    from app.models.brand_account import BrandAccount

    token = pending["token"]
    candidates_by_id = {c["ig_user_id"]: c for c in pending.get("candidates", [])}
    chosen_list = [candidates_by_id[i] for i in ig_user_ids if i in candidates_by_id]
    if not chosen_list:
        raise HTTPException(status_code=400, detail="Those accounts weren't part of this connection session.")

    is_personal = (not brand_id) or brand_id == BrandAccount.personal_brand_id(user_id)
    now = datetime.utcnow().isoformat()

    connected = []
    for chosen in chosen_list:
        conn_doc = {
            "id": chosen["ig_user_id"],
            "user_id": user_id,
            "platform": "instagram",
            "connected_via": "instagram_direct_oauth",
            "ig_user_id": chosen["ig_user_id"],
            "page_id": chosen["page_id"],
            "page_access_token": chosen["page_access_token"],
            "username": chosen["username"],
            "account_name": chosen["username"],
            "profile_picture_url": chosen.get("profile_picture_url"),
            "connection_status": "active",
            "connected_at": now,
            "updated_at": now,
        }
        if not is_personal:
            conn_doc["brand_id"] = brand_id

        await db["social_connections"].update_one(
            {"id": chosen["ig_user_id"]}, {"$set": conn_doc}, upsert=True,
        )
        connected.append({"ig_user_id": chosen["ig_user_id"], "username": chosen["username"]})

    # Only the accounts the user picked are consumed — anything left in
    # candidates that wasn't chosen this call stays available for a follow-up
    # pick, so connecting one now doesn't burn the rest of the session.
    remaining = [c for c in pending.get("candidates", []) if c["ig_user_id"] not in {r["ig_user_id"] for r in connected}]
    if remaining:
        await db["pending_instagram_connections"].update_one(
            {"token": token}, {"$set": {"candidates": remaining}}
        )
    else:
        await db["pending_instagram_connections"].delete_one({"token": token})

    return UriResponse.get_single_data_response("instagram_connected", {
        "connected": connected,
        "total": len(connected),
    })


@router.get("/connect/callback/outstand")
async def outstand_oauth_callback(
    sessionToken: Optional[str] = Query(None),
    session_token: Optional[str] = Query(None),
    session: Optional[str] = Query(None),
    account_id: Optional[str] = Query(None),
    username: Optional[str] = Query(None),
    network_unique_id: Optional[str] = Query(None),
    network: Optional[str] = Query(None),
    requested_network: Optional[str] = Query(None),
    success: Optional[str] = Query(None),
    error: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
):
    """
    OAuth callback — Outstand redirects the user's browser here after they
    authorise on the social platform. No JWT required.

    Two possible flows:
    1. Session token flow (Facebook, LinkedIn etc.):
       Outstand sends sessionToken → redirect frontend to pending/finalize.
    2. Direct flow (X/Twitter OAuth 2.0, TikTok):
       Outstand sends account_id + username directly → redirect frontend
       with account details so it can call POST /connect/finalize-outstand-direct.
       Outstand doesn't reliably echo back which network this is (confirmed
       live for TikTok — no `network` param on the callback at all), so
       `requested_network` — the network we asked for, round-tripped through
       our own redirect_uri at initiate time (see initiate_connection_flow) —
       is the dependable source; `network` (if Outstand ever does send it) wins
       when present.

    source: "onboarding" → redirect to brand-setup, "settings" → redirect to settings/social-accounts
    """
    import urllib.parse

    web_app_url = settings.WEB_APP_URL.strip("'\"")
    is_settings = source == "settings"
    base_redirect = f"{web_app_url}/settings/social-accounts/" if is_settings else f"{web_app_url}/social-media/brand-setup/"

    if error:
        encoded_error = urllib.parse.quote(error)
        return RedirectResponse(f"{base_redirect}?connected=false&error={encoded_error}")

    # Direct flow — X OAuth 2.0 / TikTok return account_id immediately
    if success == "true" and account_id:
        params = f"account_id={urllib.parse.quote(account_id)}&connected=direct"
        if username:
            params += f"&username={urllib.parse.quote(username)}"
        if network_unique_id:
            params += f"&network_unique_id={urllib.parse.quote(network_unique_id)}"
        effective_network = network or requested_network
        if effective_network:
            params += f"&network={urllib.parse.quote(effective_network)}"
        return RedirectResponse(f"{base_redirect}?{params}")

    # Session token flow
    token_value = sessionToken or session_token or session
    if not token_value:
        return RedirectResponse(f"{base_redirect}?connected=false&error=missing_session_token")

    return RedirectResponse(
        f"{base_redirect}?sessionToken={urllib.parse.quote(token_value)}&connected=pending"
    )


@router.get("/connect/pending/{session_token}")
async def get_pending_connection(
    session_token: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    Step 2 of the social connection flow.

    Returns the list of pages/accounts the user can connect for this session.
    The frontend shows these to the user for selection before finalising.
    Session tokens expire — call this promptly after the OAuth callback.
    """
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")

    return await SocialAccountService.get_pending_connection(session_token, db=db)


@router.post("/connect/finalize")
async def finalize_social_connection(
    request: FinalizeConnectionRequest,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """
    Step 3 of the social connection flow (completes onboarding step 2).

    Finalises the OAuth connection for the selected pages/accounts.
    Stores the connected account IDs locally for publishing.
    Call GET /connections after this to see all connected accounts.
    """
    return await SocialAccountService.finalize_connection(
        db=db,
        user_id=ctx["user_id"],
        session_token=request.session_token,
        selected_page_ids=request.selected_page_ids,
        brand_id=ctx["brand_id"],
    )


@router.post("/connect/finalize-outstand-direct")
async def finalize_outstand_direct(
    account_id: str,
    network: str,
    username: Optional[str] = None,
    network_unique_id: Optional[str] = None,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """
    Finalizes an Outstand connection that used the "direct" callback shape —
    Outstand returns the connected account_id immediately (TikTok, X) instead
    of a session token requiring a separate page-selection step, so there was
    never a finalize call to persist it. Was previously silently unhandled by
    the frontend, so the connection only ever surfaced via a live Outstand
    lookup at publish time — the account never showed as "Connected" and the
    doc that fallback wrote had no `id` field, colliding with the unique
    index the moment a second such doc landed (the `id: null` duplicate-key
    errors seen repeatedly in logs). Mirrors finalize_connection's doc shape
    (explicit `id: account_id`) to avoid that collision.
    """
    from app.models.brand_account import BrandAccount
    user_id = ctx["user_id"]
    brand_id = ctx["brand_id"]
    is_personal = (not brand_id) or brand_id == BrandAccount.personal_brand_id(user_id)

    now = datetime.utcnow()
    doc = {
        "id": account_id,
        "user_id": user_id,
        "platform": network,
        "outstand_account_id": account_id,
        "username": username,
        "account_name": username,
        "network_unique_id": network_unique_id,
        "connection_status": "active",
        "connected_via": "outstand",
        "connected_at": now,
        "updated_at": now,
    }
    if not is_personal:
        doc["brand_id"] = brand_id

    # Only an earlier Outstand connection is replaced. A direct Meta connection for the same
    # platform carries the Page token the inbox needs, which Outstand never provides, so
    # deleting it here silently stopped DMs and auto-replies for that brand.
    brand_scope = {"user_id": user_id} if is_personal else {"brand_id": brand_id}
    await db["social_connections"].delete_many({
        "$or": [
            {"id": account_id},
            {**brand_scope, "platform": network, "connected_via": "outstand"},
        ]
    })
    await db["social_connections"].insert_one(doc)

    return UriResponse.get_single_data_response("account_connected", {
        "outstand_account_id": account_id,
        "platform": network,
        "username": username,
    })


@router.get("/connections")
async def get_user_connections(
    ctx: dict = Depends(get_flexible_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """Get social accounts connected for the active brand (isolated per brand)."""
    return await SocialAccountService.get_user_connections(
        db=db, user_id=ctx["user_id"], brand_id=ctx["brand_id"]
    )


@router.delete("/connections/account/{outstand_account_id}")
async def disconnect_social_account(
    outstand_account_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """
    Permanently disconnect a social account for the active brand.
    Use the outstand_account_id returned by GET /connections.
    This revokes OAuth tokens — the user must reconnect via /connect/initiate.
    """
    return await SocialAccountService.disconnect_account(
        db=db,
        user_id=ctx["user_id"],
        outstand_account_id=outstand_account_id,
        brand_id=ctx["brand_id"],
    )


@router.delete("/connections/platform/{platform}")
async def disconnect_all_for_platform(
    platform: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """
    Disconnect every currently-connected account for one platform, for the
    active brand — the "Disconnect All" action when multiple pages/accounts
    are connected to the same platform.
    """
    return await SocialAccountService.disconnect_all_for_platform(
        db=db,
        user_id=ctx["user_id"],
        platform=platform,
        brand_id=ctx["brand_id"],
    )


@router.delete("/connections/instagram-direct/{ig_user_id}")
async def disconnect_instagram_direct(
    ig_user_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """
    Disconnect an Instagram account connected via direct OAuth for the active brand.
    """
    from app.models.brand_account import BrandAccount
    user_id = ctx["user_id"]
    brand_id = ctx["brand_id"]
    is_personal = (not brand_id) or brand_id == BrandAccount.personal_brand_id(user_id)
    personal_bid = BrandAccount.personal_brand_id(user_id)

    if is_personal:
        delete_filter = {
            "ig_user_id": ig_user_id,
            "user_id": user_id,
            "$or": [
                {"brand_id": {"$exists": False}},
                {"brand_id": None},
                {"brand_id": personal_bid},
            ],
        }
    else:
        delete_filter = {"ig_user_id": ig_user_id, "brand_id": brand_id}

    result = await db["social_connections"].delete_one(delete_filter)
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Instagram connection not found")

    return {"status": True, "responseMessage": "Instagram account disconnected"}


@router.delete("/connections/facebook-direct")
async def disconnect_facebook_direct(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """
    Disconnect a Facebook Page connected via direct OAuth for the active brand.
    """
    from app.models.brand_account import BrandAccount
    user_id = ctx["user_id"]
    brand_id = ctx["brand_id"]
    is_personal = (not brand_id) or brand_id == BrandAccount.personal_brand_id(user_id)
    personal_bid = BrandAccount.personal_brand_id(user_id)

    if is_personal:
        delete_filter = {
            "user_id": user_id,
            "platform": "facebook",
            "connected_via": "facebook_direct_oauth",
            "$or": [
                {"brand_id": {"$exists": False}},
                {"brand_id": None},
                {"brand_id": personal_bid},
            ],
        }
    else:
        delete_filter = {"brand_id": brand_id, "platform": "facebook", "connected_via": "facebook_direct_oauth"}

    result = await db["social_connections"].delete_one(delete_filter)
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Facebook connection not found")

    return {"status": True, "responseMessage": "Facebook page disconnected"}


@router.delete("/connections/tiktok-direct")
async def disconnect_tiktok_direct(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_active_brand_context),
):
    """
    Disconnect a TikTok account connected via direct OAuth for the active brand.
    """
    from app.models.brand_account import BrandAccount
    user_id = ctx["user_id"]
    brand_id = ctx["brand_id"]
    is_personal = (not brand_id) or brand_id == BrandAccount.personal_brand_id(user_id)
    personal_bid = BrandAccount.personal_brand_id(user_id)

    if is_personal:
        delete_filter = {
            "user_id": user_id,
            "platform": "tiktok",
            "connected_via": "tiktok_direct_oauth",
            "$or": [
                {"brand_id": {"$exists": False}},
                {"brand_id": None},
                {"brand_id": personal_bid},
            ],
        }
    else:
        delete_filter = {"brand_id": brand_id, "platform": "tiktok", "connected_via": "tiktok_direct_oauth"}

    result = await db["social_connections"].delete_one(delete_filter)
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="TikTok connection not found")

    return {"status": True, "responseMessage": "TikTok account disconnected"}


# ==============================================================================
# ONBOARDING ENDPOINTS
# ==============================================================================

@router.get("/onboarding/status")
async def get_onboarding_status(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    Returns the user's onboarding completion state.

    step_1_complete — brand profile saved
    step_2_complete — at least one social account connected
    current_step    — the step the user should be on (1, 2, or null if done)
    """
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")

    return await SocialAccountService.get_onboarding_status(db=db, user_id=user_id)

# ==============================================================================
# APPROVAL WORKFLOW ENDPOINTS
# ==============================================================================

@router.post("/approve")
async def approve_content(
    request: ApprovalRequest,
    background_tasks: BackgroundTasks,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token)
):
    """
    Approve content drafts with scheduling options
    
    Options:
    - immediate: Publish right away
    - schedule: Schedule for specific time
    - save_draft: Just approve without publishing
    """
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")
    
    try:
        result = await ApprovalWorkflowService.approve_content(
            db=db,
            user_id=user_id,
            draft_ids=request.draft_ids,
            schedule_option=request.schedule_option,
            scheduled_datetime=request.scheduled_datetime,
            approval_notes=request.approval_notes,
            tiktok_settings=request.tiktok.model_dump() if request.tiktok else None,
        )

        return result
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/drafts/{draft_id}/regenerate-image")
async def regenerate_draft_image(
    draft_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token)
):
    """
    Regenerate the image for an existing draft using user feedback.
    PRD 3.2 & 4.2: Image Retry Rules
    - First retry: FREE
    - Second retry: 1 credit (requires confirmation)

    Clears the current image immediately (frontend shows shimmer),
    then generates a new image in the background incorporating the feedback.
    """
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")

    body = await request.json()
    feedback = (body.get("feedback") or "").strip()
    if not feedback:
        raise HTTPException(status_code=400, detail="feedback is required")

    # PRD 3.3: Check if user confirmed second retry (optional - for second retry)
    confirmed = body.get("confirmed", False)

    # Verify the draft belongs to this user and get retry count
    draft = await db["content_drafts"].find_one(
        {"$or": [{"id": draft_id}, {"draft_id": draft_id}], "user_id": user_id},
        {"_id": 0, "id": 1, "image_retry_count": 1, "request_id": 1},
    )
    if not draft:
        raise HTTPException(status_code=404, detail="Draft not found")

    # PRD 4.3: Track image retry count per campaign
    image_retry_count = draft.get("image_retry_count", 0)

    # PRD 3.2 & 4.2: First retry is FREE, second retry requires 1 credit
    if image_retry_count >= 1:
        # This is the second or later retry - requires credit
        # PRD 3.3: Show confirmation prompt before second retry
        if not confirmed:
            return JSONResponse(
                status_code=200,
                content={
                    "status": True,
                    "responseCode": 200,
                    "responseMessage": "This action will use 1 credit. Continue?",
                    "responseData": {
                        "requires_confirmation": True,
                        "requires_credit": True,
                        "image_retry_count": image_retry_count,
                        "message": "This action will use 1 credit. Continue?"
                    }
                }
            )

        # User confirmed - check and deduct credit
        from app.services.CreditService import credit_service
        from app.services.TrialService import trial_service

        is_trial_user = await trial_service.has_active_trial(user_id)

        if is_trial_user:
            request_id = draft.get("request_id", draft_id)
            deducted = await trial_service.deduct_trial_credit(
                user_id=user_id,
                campaign_id=request_id,
                reason="image_retry",
            )
        else:
            has_credits = await credit_service.check_sufficient_credits(user_id, required=1)
            if not has_credits:
                # PRD 8: Out of credits - block action
                return JSONResponse(
                    status_code=402,
                    content={
                        "status": False,
                        "responseCode": 402,
                        "responseMessage": "You've run out of credits. Upgrade to continue.",
                        "responseData": {
                            "credits_remaining": 0,
                            "upgrade_url": "/pricing"
                        }
                    }
                )

            # Deduct 1 credit for second retry
            request_id = draft.get("request_id", draft_id)
            deducted = await credit_service.deduct_credit(
                user_id=user_id,
                campaign_id=request_id,
                reason="image_retry",
                retry_count=image_retry_count
            )

        if not deducted:
            return JSONResponse(
                status_code=402,
                content={
                    "status": False,
                    "responseCode": 402,
                    "responseMessage": "Failed to deduct credit. Please try again.",
                    "responseData": {}
                }
            )

    # PRD 4.3: Increment image retry count and clear image
    from datetime import datetime as _dt
    await db["content_drafts"].update_one(
        {"$or": [{"id": draft_id}, {"draft_id": draft_id}]},
        {
            "$set": {
                "image_url": None,
                "has_image": True,
                "image_failed": False,
                "updated_at": _dt.utcnow()
            },
            "$inc": {"image_retry_count": 1}  # Track retry count
        },
    )

    from app.agents.social_media_manager.services.image_content_service import ImageContentService
    background_tasks.add_task(
        ImageContentService.regenerate_image_for_draft,
        draft_id=draft_id,
        user_id=user_id,
        feedback=feedback,
        db=db,
    )

    from app.domain.responses.uri_response import UriResponse
    return UriResponse.get_single_data_response(
        "regenerate_image",
        {
            "draft_id": draft_id,
            "status": "generating",
            "image_retry_count": image_retry_count + 1,
            "credit_deducted": image_retry_count >= 1  # True if credit was deducted
        }
    )


@router.post("/drafts/{draft_id}/edit-image")
async def edit_draft_image(
    draft_id: str,
    request: Request,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token)
):
    """
    Edit image in-place using user feedback
    PRD: URI-Social-Image-Editing-PRD.docx

    In-place editing preserves everything the user likes about the current image
    and only changes what they request. Unlike regeneration, this keeps the same
    layout, composition, and style.

    Edit categories:
    - text_edit: Change text (price, dates, etc.) - FREE
    - style_edit: Change colors, brightness, spacing - FREE
    - content_edit: Add/remove elements - 1 free, then 1 credit
    - full_redesign: Complete redo - 1 credit
    """
    from app.agents.social_media_manager.services.image_editing_service import ImageEditingService

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")

    body = await request.json()
    feedback = (body.get("feedback") or "").strip()
    if not feedback:
        raise HTTPException(status_code=400, detail="feedback is required")

    # Optional: force_category parameter from quick buttons (bypasses classifier)
    force_category = body.get("force_category")
    # Optional: which slide of a carousel draft this edit targets. Omitted (or
    # None) for a regular single-image draft.
    slide_index = body.get("slide_index")

    # Call the editing service
    result = await ImageEditingService.edit_image_for_draft(
        draft_id=draft_id,
        user_id=user_id,
        feedback=feedback,
        db=db,
        force_category=force_category,
        slide_index=slide_index,
    )

    # Return the result (could be success, credit warning, or error)
    return JSONResponse(
        status_code=200 if result.get("status") else 400,
        content=result
    )


@router.post("/drafts/{draft_id}/logo/reposition")
async def reposition_draft_logo(
    draft_id: str,
    request: Request,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token)
):
    """
    Move/resize the logo on an already-generated draft's image — a plain
    deterministic paste onto the saved logo-free background, no AI call,
    so nothing else in the image can change. See LogoRepositionService for
    why this exists as its own path separate from the Canvas Editor.

    Body: {x, y, width, height, slide_index?} — all in pixels on the
    original generated image (not the on-screen rendered size), slide_index
    only for a carousel draft's specific slide.
    """
    from app.agents.social_media_manager.services.logo_reposition_service import LogoRepositionService

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")

    body = await request.json()
    for field in ("x", "y", "width", "height"):
        if field not in body:
            raise HTTPException(status_code=400, detail=f"{field} is required")

    result = await LogoRepositionService.reposition(
        draft_id=draft_id,
        user_id=user_id,
        x=int(body["x"]),
        y=int(body["y"]),
        width=int(body["width"]),
        height=int(body["height"]),
        db=db,
        slide_index=body.get("slide_index"),
    )

    return JSONResponse(
        status_code=200 if result.get("status") else 400,
        content=result
    )


@router.post("/drafts/{draft_id}/undo-image")
async def undo_draft_image_edit(
    draft_id: str,
    request: Request,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token)
):
    """
    Undo last image edit and restore previous version
    PRD Section 5.3: Undo Function

    Restores the exact previous version from version history.
    FREE - no API call, just database restore.
    """
    from app.agents.social_media_manager.services.image_editing_service import ImageEditingService

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")

    # Optional JSON body: {"slide_index": N} for undoing one carousel slide.
    # A plain-image undo sends no body at all, so a parse failure just means
    # "regular draft, no slide" rather than an error.
    slide_index = None
    try:
        body = await request.json()
        if isinstance(body, dict):
            slide_index = body.get("slide_index")
    except Exception:
        pass

    # Call undo service
    result = await ImageEditingService.undo_image_edit(
        db=db,
        draft_id=draft_id,
        user_id=user_id,
        slide_index=slide_index,
    )

    return JSONResponse(
        status_code=200 if result.get("status") else 400,
        content=result
    )


# ==============================================================================
# CAROUSEL EDITING ENDPOINTS
# ==============================================================================

@router.patch("/drafts/{draft_id}/slides/{slide_index}")
async def update_carousel_slide(
    draft_id: str,
    slide_index: int,
    request: Request,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token)
):
    """
    Update text (headline/body) of a single carousel slide.
    Does NOT regenerate the image - only updates text.
    """
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")

    body = await request.json()
    headline = body.get("headline")
    body_text = body.get("body")
    image_url = body.get("image_url")

    if not headline and not body_text and image_url is None:
        raise HTTPException(status_code=400, detail="headline, body, or image_url is required")

    # Verify draft exists and belongs to user
    draft = await db["content_drafts"].find_one(
        {"$or": [{"id": draft_id}, {"draft_id": draft_id}], "user_id": user_id}
    )
    if not draft:
        raise HTTPException(status_code=404, detail="Draft not found")

    # Verify it's a carousel
    if draft.get("post_type") != "carousel":
        raise HTTPException(status_code=400, detail="This endpoint is only for carousel posts")

    # Verify slide exists
    slides = draft.get("slides", [])
    if slide_index < 0 or slide_index >= len(slides):
        raise HTTPException(status_code=400, detail=f"Slide index {slide_index} out of range (0-{len(slides)-1})")

    # Build update fields
    update_fields = {}
    if headline:
        update_fields[f"slides.{slide_index}.headline"] = headline.strip()
    if body_text:
        update_fields[f"slides.{slide_index}.body"] = body_text.strip()
    if image_url is not None:
        update_fields[f"slides.{slide_index}.image_url"] = image_url
        update_fields[f"slides.{slide_index}.image_failed"] = False
        update_fields["has_image"] = True
    update_fields["updated_at"] = datetime.utcnow()

    # Update the slide
    result = await db["content_drafts"].update_one(
        {"id": draft_id},
        {"$set": update_fields}
    )

    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Draft not found")

    return JSONResponse(
        status_code=200,
        content={
            "status": True,
            "responseMessage": f"Slide {slide_index + 1} updated successfully",
            "responseData": {
                "slide_index": slide_index,
                "updated_fields": list(update_fields.keys())
            }
        }
    )


@router.post("/drafts/{draft_id}/slides/{slide_index}/regenerate-image")
async def regenerate_carousel_slide_image(
    draft_id: str,
    slide_index: int,
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token)
):
    """
    Regenerate the image for a single carousel slide.
    Optionally accepts feedback for adjustments.
    """
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")

    body = await request.json()
    feedback = body.get("feedback", "").strip()

    # Verify draft exists and belongs to user
    draft = await db["content_drafts"].find_one(
        {"$or": [{"id": draft_id}, {"draft_id": draft_id}], "user_id": user_id}
    )
    if not draft:
        raise HTTPException(status_code=404, detail="Draft not found")

    # Verify it's a carousel
    if draft.get("post_type") != "carousel":
        raise HTTPException(status_code=400, detail="This endpoint is only for carousel posts")

    # Verify slide exists
    slides = draft.get("slides", [])
    if slide_index < 0 or slide_index >= len(slides):
        raise HTTPException(status_code=400, detail=f"Slide index {slide_index} out of range (0-{len(slides)-1})")

    slide = slides[slide_index]
    retry_count = slide.get("image_retry_count", 0)

    # Check retry limits (first retry free, subsequent cost credits)
    if retry_count >= 1:
        # Check if user has credits
        from app.agents.social_media_manager.services.credit_service import CreditService
        credit_service = CreditService(db)
        has_credits = await credit_service.check_sufficient_credits(user_id, 1)

        if not has_credits:
            return JSONResponse(
                status_code=402,
                content={
                    "status": False,
                    "responseCode": "insufficient_credits",
                    "responseMessage": "You need 1 credit to regenerate this slide again"
                }
            )

        # Deduct credit
        await credit_service.deduct_credit(
            user_id=user_id,
            campaign_id=draft_id,
            reason=f"carousel_slide_{slide_index}_regenerate"
        )

    # Increment retry count
    await db["content_drafts"].update_one(
        {"id": draft_id},
        {"$inc": {f"slides.{slide_index}.image_retry_count": 1}}
    )

    # Get brand context for regeneration
    brand_profile = await db["brand_profiles"].find_one({"user_id": user_id})
    brand_context = BrandProfileService.to_brand_context(brand_profile or {})

    # Build slide content
    slide_content = f"{slide.get('headline', '')} {slide.get('body', '')}".strip()

    # Regenerate image in background
    total_slides = len(slides)
    carousel_id = draft.get("id")

    background_tasks.add_task(
        _generate_image_bg,
        draft_id=draft_id,
        platform=draft.get("platform", "instagram"),
        content=slide_content,
        seed_content=slide_content,
        brand_context=brand_context,
        db=db,
        reference_image=None,
        post_type="carousel",
        slide_index=slide_index,
        image_model=None,
        total_slides=total_slides,
        carousel_id=carousel_id,
    )

    return JSONResponse(
        status_code=200,
        content={
            "status": True,
            "responseMessage": f"Regenerating image for slide {slide_index + 1}...",
            "responseData": {
                "slide_index": slide_index,
                "retry_count": retry_count + 1,
                "credit_charged": retry_count >= 1
            }
        }
    )


@router.delete("/drafts/{draft_id}/slides/{slide_index}")
async def delete_carousel_slide(
    draft_id: str,
    slide_index: int,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token)
):
    """
    Delete a single slide from a carousel.
    Minimum 2 slides required (can't delete if only 2 left).
    """
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")

    # Verify draft exists and belongs to user
    draft = await db["content_drafts"].find_one(
        {"$or": [{"id": draft_id}, {"draft_id": draft_id}], "user_id": user_id}
    )
    if not draft:
        raise HTTPException(status_code=404, detail="Draft not found")

    # Verify it's a carousel
    if draft.get("post_type") != "carousel":
        raise HTTPException(status_code=400, detail="This endpoint is only for carousel posts")

    # Verify slide exists
    slides = draft.get("slides", [])
    if slide_index < 0 or slide_index >= len(slides):
        raise HTTPException(status_code=400, detail=f"Slide index {slide_index} out of range (0-{len(slides)-1})")

    # Check minimum slides
    if len(slides) <= 2:
        raise HTTPException(status_code=400, detail="Cannot delete slide. Minimum 2 slides required.")

    # Remove the slide and renumber remaining slides
    slides.pop(slide_index)
    for i, slide in enumerate(slides):
        slide["slide_number"] = i + 1

    # Update draft
    await db["content_drafts"].update_one(
        {"id": draft_id},
        {"$set": {"slides": slides, "updated_at": datetime.utcnow()}}
    )

    return JSONResponse(
        status_code=200,
        content={
            "status": True,
            "responseMessage": f"Slide {slide_index + 1} deleted successfully",
            "responseData": {
                "deleted_slide_index": slide_index,
                "remaining_slides": len(slides)
            }
        }
    )


@router.post("/drafts/{draft_id}/slides/reorder")
async def reorder_carousel_slides(
    draft_id: str,
    request: Request,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token)
):
    """
    Reorder carousel slides based on new index array.

    Request body:
    {
        "new_order": [2, 0, 1, 3]  // New positions (0-indexed)
    }
    """
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")

    body = await request.json()
    new_order = body.get("new_order", [])

    if not new_order or not isinstance(new_order, list):
        raise HTTPException(status_code=400, detail="new_order array is required")

    # Verify draft exists and belongs to user
    draft = await db["content_drafts"].find_one(
        {"$or": [{"id": draft_id}, {"draft_id": draft_id}], "user_id": user_id}
    )
    if not draft:
        raise HTTPException(status_code=404, detail="Draft not found")

    # Verify it's a carousel
    if draft.get("post_type") != "carousel":
        raise HTTPException(status_code=400, detail="This endpoint is only for carousel posts")

    slides = draft.get("slides", [])

    # Validate new_order
    if len(new_order) != len(slides):
        raise HTTPException(
            status_code=400,
            detail=f"new_order length ({len(new_order)}) must match slides count ({len(slides)})"
        )

    if set(new_order) != set(range(len(slides))):
        raise HTTPException(
            status_code=400,
            detail="new_order must contain each index exactly once (e.g., [2, 0, 1])"
        )

    # Reorder slides
    try:
        reordered_slides = [slides[i] for i in new_order]
    except IndexError as e:
        raise HTTPException(status_code=400, detail=f"Invalid index in new_order: {e}")

    # Update slide_number after reorder
    for i, slide in enumerate(reordered_slides):
        slide["slide_number"] = i + 1

    # Update draft
    await db["content_drafts"].update_one(
        {"id": draft_id},
        {"$set": {"slides": reordered_slides, "updated_at": datetime.utcnow()}}
    )

    return JSONResponse(
        status_code=200,
        content={
            "status": True,
            "responseMessage": "Slides reordered successfully",
            "responseData": {
                "old_order": list(range(len(slides))),
                "new_order": new_order,
                "total_slides": len(reordered_slides)
            }
        }
    )


class TikTokAutoAddMusicRequest(BaseModel):
    enabled: bool


@router.patch("/drafts/{draft_id}/tiktok-auto-add-music")
async def set_tiktok_auto_add_music(
    draft_id: str,
    request: TikTokAutoAddMusicRequest,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
):
    """Toggle TikTok's automatic background-music pick for a single-image or
    carousel draft (Music PRD MUS-PRD-01 §2.2/§8, resolved 2026-09-15):
    TikTok's Content Posting API exposes no way to choose a specific track
    for photo/carousel posts — auto_add_music is the ONLY music control that
    exists there, and it's TikTok's own algorithmic pick, not ours. This just
    persists the user's yes/no; approval_workflow_service.py reads it at
    publish time and only forwards it for non-video TikTok drafts (Outstand's
    own docs: the field is "ignored for videos" anyway)."""
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")

    result = await db["content_drafts"].update_one(
        {"id": draft_id, "user_id": user_id},
        {"$set": {"tiktok_auto_add_music": request.enabled, "updated_at": datetime.utcnow()}},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Draft not found")
    return {"status": True, "responseMessage": "Updated", "responseData": {"tiktok_auto_add_music": request.enabled}}


class InstagramAudioChoice(BaseModel):
    audio_id: str = Field(..., pattern=r"^\d{1,40}$")
    title: str = Field("", max_length=200)
    artist: str = Field("", max_length=200)
    audio_volume: int = Field(100, ge=1, le=100)   # the music
    video_volume: int = Field(100, ge=1, le=100)   # the Reel's own sound


class InstagramAudioRequest(BaseModel):
    audio: Optional[InstagramAudioChoice] = None   # None removes the music


@router.get("/instagram/audio/search")
async def search_instagram_audio(
    q: Optional[str] = Query(None, max_length=100),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
):
    """Licensed music for an Instagram Reel (Instagram Audio API); trending when `q` is empty. Music
    can only be attached to Reels — Instagram's API has no audio option for images, carousels or Stories."""
    from app.agents.social_media_manager.services import instagram_audio

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")
    conn = await db["social_connections"].find_one(
        {"user_id": user_id, "platform": "instagram"},
        {"_id": 0, "page_access_token": 1, "ig_user_id": 1},
    )
    if not conn or not conn.get("page_access_token") or not conn.get("ig_user_id"):
        raise HTTPException(status_code=400, detail="No connected Instagram account found. Connect your account first.")
    try:
        tracks = await instagram_audio.search_music(conn["ig_user_id"], conn["page_access_token"], q)
    except instagram_audio.AudioSearchError as e:
        raise HTTPException(status_code=502, detail=str(e))
    return UriResponse.get_single_data_response("instagram_audio", {"tracks": tracks})


@router.patch("/drafts/{draft_id}/instagram-audio")
async def set_instagram_audio(
    draft_id: str,
    request: InstagramAudioRequest,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
):
    """Choose (or, with audio=null, remove) the music track for a Reel draft. Stored on the draft so an
    immediate publish and a scheduled one both attach it (approval_workflow_service / video_publish_service)."""
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")
    draft = await db["content_drafts"].find_one({"id": draft_id, "user_id": user_id}, {"_id": 0, "video_url": 1})
    if not draft:
        raise HTTPException(status_code=404, detail="Draft not found")
    if not draft.get("video_url"):
        raise HTTPException(status_code=400, detail="Instagram only supports music on Reels (video posts).")

    audio = request.audio.model_dump() if request.audio else None
    await db["content_drafts"].update_one(
        {"id": draft_id, "user_id": user_id},
        {"$set": {"instagram_audio": audio, "updated_at": datetime.utcnow()}},
    )
    return UriResponse.get_single_data_response("instagram_audio", {"instagram_audio": audio})


@router.delete("/drafts/{draft_id}")
async def delete_draft(
    draft_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """Permanently delete a content draft — scoped to the active brand.

    Previously scoped by the bare developer user_id from flexible_auth, so
    under multi-tenant mode any end-user could delete any other end-user's
    draft by id. Now brand-scoped like GET/PATCH /drafts/{id} above.
    """
    user_id = ctx["user_id"]
    scope = _brand_scope(user_id, ctx["brand_id"])

    result = await db["content_drafts"].delete_one({**scope, "id": draft_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Draft not found")

    from app.domain.responses.uri_response import UriResponse
    return UriResponse.delete_response("draft", is_deleted=True)


class SyncImageRequest(BaseModel):
    source_draft_id: str
    target_draft_ids: List[str]


@router.post("/image-sync")
async def sync_image_across_drafts(
    request: SyncImageRequest,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    Copy images from a source draft to one or more target drafts (same user only).
    For carousel drafts: syncs all slide image_urls (targets must have the same slide count).
    For feed/story drafts: syncs the single image_url.
    """
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")

    from app.domain.responses.uri_response import UriResponse

    source = await db["content_drafts"].find_one(
        {"id": request.source_draft_id, "user_id": user_id},
    )
    if not source:
        raise HTTPException(status_code=404, detail="Source draft not found")

    if not request.target_draft_ids:
        raise HTTPException(status_code=422, detail="No target draft IDs provided")

    is_carousel = source.get("post_type") == "carousel"
    updated_count = 0
    skipped = []

    if is_carousel:
        source_slides = source.get("slides") or []
        if not source_slides or not any(s.get("image_url") for s in source_slides):
            raise HTTPException(status_code=422, detail="Source carousel has no slide images yet")

        source_image_urls = [s.get("image_url") for s in source_slides]

        targets = await db["content_drafts"].find(
            {"id": {"$in": request.target_draft_ids}, "user_id": user_id}
        ).to_list(length=50)

        for target in targets:
            target_slides = target.get("slides") or []
            if len(target_slides) != len(source_slides):
                skipped.append({"id": target.get("id"), "reason": f"slide count mismatch ({len(target_slides)} vs {len(source_slides)})"})
                continue

            updated_slides = []
            for i, slide in enumerate(target_slides):
                updated_slides.append({**slide, "image_url": source_image_urls[i]})

            await db["content_drafts"].update_one(
                {"id": target.get("id"), "user_id": user_id},
                {"$set": {"slides": updated_slides, "has_image": True, "updated_at": datetime.utcnow()}},
            )
            updated_count += 1
    else:
        image_url = source.get("image_url")
        if not image_url:
            raise HTTPException(status_code=422, detail="Source draft has no image yet")

        result = await db["content_drafts"].update_many(
            {"id": {"$in": request.target_draft_ids}, "user_id": user_id},
            {"$set": {"image_url": image_url, "has_image": True, "updated_at": datetime.utcnow()}},
        )
        updated_count = result.modified_count

    return UriResponse.get_single_data_response("sync_image", {
        "updated_count": updated_count,
        "source_draft_id": request.source_draft_id,
        "is_carousel": is_carousel,
        "skipped": skipped,
    })


@router.post("/deny")
async def deny_content(
    request: DenialRequest,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token)
):
    """Deny content drafts with optional regeneration request"""
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")
    
    try:
        result = await ApprovalWorkflowService.deny_content(
            db=db,
            user_id=user_id,
            draft_ids=request.draft_ids,
            denial_reason=request.denial_reason,
            request_regeneration=request.request_regeneration
        )
        return result
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/drafts/{draft_id}/unschedule")
async def unschedule_draft(
    draft_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """Move a scheduled draft back to draft status."""
    user_id = ctx["user_id"]
    scope = _brand_scope(user_id, ctx["brand_id"])

    draft = await db["content_drafts"].find_one({**scope, "id": draft_id})
    if not draft:
        raise HTTPException(status_code=404, detail="Draft not found")

    await db["content_drafts"].update_one(
        {"id": draft_id},
        {"$set": {
            "status": "draft",
            "scheduled_date": None,
            "platform_post_id": None,
            "user_id": user_id,  # ensure user_id is on the doc so fetchDrafts finds it
            "updated_at": datetime.utcnow(),
        }},
    )
    from app.domain.responses.uri_response import UriResponse
    return UriResponse.get_single_data_response("unschedule", {"draft_id": draft_id, "status": "draft"})


@router.post("/drafts/{draft_id}/restore")
async def restore_draft(
    draft_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_active_brand_context),
):
    """Move an archived draft (denied / replaced / publish_failed) back to draft status, clearing the error/denial state that put it there."""
    user_id = ctx["user_id"]
    scope = _brand_scope(user_id, ctx["brand_id"])

    draft = await db["content_drafts"].find_one({**scope, "id": draft_id})
    if not draft:
        raise HTTPException(status_code=404, detail="Draft not found")
    if draft.get("status") not in ("denied", "replaced", "publish_failed"):
        raise HTTPException(status_code=400, detail="Only archived drafts can be restored")

    await db["content_drafts"].update_one(
        {"id": draft_id},
        {
            "$set": {
                "status": "draft",
                "user_id": user_id,  # ensure user_id is on the doc so fetchDrafts finds it
                "updated_at": datetime.utcnow(),
            },
            "$unset": {
                "error_message": "",
                "publish_error_kind": "",
                "publish_retry_count": "",
                "denial_reason": "",
                "platform_post_id": "",
                "scheduled_date": "",
            },
        },
    )
    from app.domain.responses.uri_response import UriResponse
    return UriResponse.get_single_data_response("restore", {"draft_id": draft_id, "status": "draft"})


@router.put("/refine")
async def refine_content(
    request: RefinementRequest,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token)
):
    """
    Refine/edit content before approval
    
    Allows users to:
    - Edit text content
    - Modify hashtags
    - Add/remove media
    - Add refinement notes
    """
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")
    
    try:
        result = await ApprovalWorkflowService.refine_content(
            db=db,
            user_id=user_id,
            draft_id=request.draft_id,
            refinements=request.refinements
        )
        return result
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# ==============================================================================
# SCHEDULING ENDPOINTS
# ==============================================================================

@router.post("/schedule")
async def schedule_content(
    request: SchedulingRequest,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token)
):
    """Schedule approved content for future publishing"""
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")
    
    try:
        result = await ApprovalWorkflowService.schedule_content(
            db=db,
            user_id=user_id,
            draft_ids=request.draft_ids,
            scheduled_datetime=request.scheduled_datetime,
            timezone=request.timezone
        )
        return result
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/scheduled")
async def get_scheduled_content(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """Get all scheduled content for the active brand"""
    user_id = ctx["user_id"]
    scope = _brand_scope(user_id, ctx["brand_id"])

    try:
        # Scoped to the active brand (agency brands isolated; personal brand by user_id).
        requests = await db["content_requests"].find(scope, {"id": 1}).to_list(length=200)
        request_ids = [req["id"] for req in requests if req.get("id")]

        import os as _os
        _scheduled_statuses = ["scheduled", "staging_scheduled", "publish_failed", "confirming"]
        scheduled_drafts = await db["content_drafts"].find({
            "$or": [
                {**scope, "status": {"$in": _scheduled_statuses}},
                {"request_id": {"$in": request_ids}, "status": {"$in": _scheduled_statuses}},
            ]
        }).sort("scheduled_date", 1).to_list(length=100)

        # Deduplicate by draft id in case both conditions match the same doc
        seen = set()
        unique_drafts = []
        for draft in scheduled_drafts:
            key = draft.get("id") or str(draft.get("_id", ""))
            if key not in seen:
                seen.add(key)
                draft.pop("_id", None)
                unique_drafts.append(draft)

        return UriResponse.get_single_data_response("scheduled_content", {
            "user_id": user_id,
            "scheduled_drafts": unique_drafts,
            "total_scheduled": len(unique_drafts)
        })

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# ==============================================================================
# POST PERFORMANCE AND TRENDS (used by Analytics)
# ==============================================================================

@router.get("/content-calendar/performance")
async def get_calendar_performance(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """Return aggregated post performance data for the active brand."""
    user_id = ctx["user_id"]
    from app.services.PerformanceAnalyticsService import PerformanceAnalyticsService
    data = await PerformanceAnalyticsService.get_user_performance(user_id, db, brand_id=ctx["brand_id"])
    return UriResponse.get_single_data_response("performance", data)


@router.get("/content-calendar/trends")
async def get_calendar_trends(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """Return trending keywords for the active brand's industry."""
    user_id = ctx["user_id"]
    from app.services.TrendDataService import TrendDataService
    brand = await BrandProfileService.get(user_id, db, brand_id=ctx["brand_id"])
    if isinstance(brand, dict) and "responseData" in brand:
        brand = brand["responseData"]
    brand = brand or {}

    industry = brand.get("industry", "business")
    region = brand.get("region", "")
    # Build brand-specific seeds from content pillars and key products
    brand_seeds = (brand.get("content_pillars") or [])[:2] + (brand.get("key_products_services") or [])[:2]

    keywords = await TrendDataService.get_trending_keywords(
        industry, region=region, brand_seeds=brand_seeds, db=db
    )
    return UriResponse.get_single_data_response("trends", {
        "industry": industry,
        "region": region,
        "keywords": keywords,
        "count": len(keywords),
    })


# ==============================================================================
# CONTENT MANAGEMENT ENDPOINTS
# ==============================================================================

@router.get("/content-calendar")
async def get_content_calendar(
    status: Optional[str] = None,
    platform: Optional[str] = None,
    limit: int = 50,
    skip: int = 0,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """
    Get the active brand's complete content calendar

    Shows all content across different statuses:
    - draft, pending_approval, approved, scheduled, published
    """
    user_id = ctx["user_id"]

    try:
        # Brand-scoped: agency brands see only their own drafts
        query: Dict[str, Any] = _brand_scope(user_id, ctx["brand_id"])

        if status:
            query["status"] = status
        if platform:
            query["platform"] = platform

        # Use aggregation to avoid transferring large base64 image_url values from
        # MongoDB to the app server. For base64 images the pipeline emits a relative
        # proxy path (/uri-insights/social-media/draft-image/<id>) so the browser
        # fetches the image through the same gateway it uses for all API calls —
        # avoiding any ngrok/tunnel interstitial or domain-mismatch issues.
        pipeline = [
            {"$match": query},
            {"$sort": {"created_at": -1}},
            {"$skip": skip},
            {"$limit": limit},
            {"$addFields": {
                # image_url is supposed to always be a string or absent, but a
                # legacy/buggy write can leave it as some other BSON type (an
                # object, seen live — a caller stored {"url": ..., "is_video": ...}
                # instead of extracting the string). $substr/$strLenCP throw on
                # anything but a string, which previously took down this endpoint's
                # entire response for a user over ONE malformed draft among many.
                # $cond only evaluates the branch it selects, so gating on $type
                # here actually skips the unsafe string ops instead of merely
                # deciding between two branches that both still run.
                "_img_is_base64": {
                    "$cond": {
                        "if": {"$eq": [{"$type": "$image_url"}, "string"]},
                        "then": {"$eq": [{"$substr": ["$image_url", 0, 5]}, "data:"]},
                        "else": False,
                    }
                },
                "_img_exists": {
                    "$cond": {
                        "if": {"$eq": [{"$type": "$image_url"}, "string"]},
                        "then": {"$gt": [{"$strLenCP": "$image_url"}, 0]},
                        "else": False,
                    }
                },
                "_draft_key": {"$ifNull": ["$id", "$draft_id"]},
            }},
            {"$addFields": {
                "has_image": {"$or": ["$_img_exists", {"$eq": ["$has_image", True]}]},
                "image_url": {
                    "$cond": {
                        "if": "$_img_is_base64",
                        # Return a relative path — the frontend prepends its own API base URL
                        "then": {"$concat": [
                            "/social-media/draft-image/", "$_draft_key"
                        ]},
                        "else": {"$cond": {
                            "if": "$_img_exists",
                            "then": "$image_url",
                            "else": None
                        }}
                    }
                },
            }},
            {"$project": {"_id": 0, "_img_is_base64": 0, "_img_exists": 0, "_draft_key": 0}},
        ]

        drafts = await db["content_drafts"].aggregate(pipeline).to_list(length=limit)

        # Replace relative image proxy paths with full absolute URLs.
        # URI_GATEWAY_BASE_API_URL may be an internal Docker URL so we fall
        # back to URI_PUBLIC_API_URL (set in .env) or omit the image entirely
        # for base64 drafts that haven't been uploaded to imgBB yet.
        public_url = (
            getattr(settings, "URI_PUBLIC_API_URL", None)
            or getattr(settings, "URI_GATEWAY_BASE_API_URL", None)
            or ""
        ).rstrip("/")
        for draft in drafts:
            img = draft.get("image_url") or ""
            if img.startswith("/uri-insights"):
                if public_url and not public_url.startswith("http://uri-gateway"):
                    draft["image_url"] = f"{public_url}{img}"
                else:
                    # Can't serve an internal URL to the browser — hide the image
                    draft["image_url"] = None

        total_count = await db["content_drafts"].count_documents(query)

        return UriResponse.get_single_data_response("content_calendar", {
            "user_id": user_id,
            "drafts": drafts,
            "total_count": total_count,
            "filters_applied": {
                "status": status,
                "platform": platform
            },
            "pagination": {
                "skip": skip,
                "limit": limit,
                "has_more": (skip + limit) < total_count
            }
        })

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/analytics")
async def get_content_analytics(
    platform: Optional[str] = None,
    days: int = 30,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token)
):
    """Get content performance analytics"""
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")
    
    try:
        # Get user's published content
        user_requests = await db["content_requests"].find({"user_id": user_id}).to_list(length=200)
        request_ids = [req["id"] for req in user_requests]
        
        query = {
            "request_id": {"$in": request_ids},
            "status": "published"
        }
        
        if platform:
            query["platform"] = platform
        
        # Filter by date range
        from datetime import timedelta
        date_filter = datetime.utcnow() - timedelta(days=days)
        query["published_date"] = {"$gte": date_filter}
        
        published_drafts = await db["content_drafts"].find(query).to_list(length=200)
        
        # Get analytics for published content
        analytics_data = []
        for draft in published_drafts:
            analytics = await db["content_analytics"].find_one({"draft_id": draft["id"]})
            if analytics:
                if "_id" in analytics:
                    del analytics["_id"]
                analytics_data.append({
                    "draft_id": draft["id"],
                    "platform": draft["platform"],
                    "published_date": draft["published_date"],
                    "analytics": analytics
                })
        
        return UriResponse.get_single_data_response("content_analytics", {
            "user_id": user_id,
            "analytics_data": analytics_data,
            "total_published": len(published_drafts),
            "date_range_days": days,
            "platform_filter": platform
        })
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# ==============================================================================
# PERFORMANCE / ANALYTICS
# ==============================================================================

@router.get("/performance")
async def get_performance(
    days: int = 30,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """
    Fetch real-time post analytics from Outstand for the active brand's published drafts.
    Returns aggregated summary + per-post breakdown + per-platform summary.
    """
    user_id = ctx["user_id"]
    brand_id = ctx["brand_id"]
    _conn_scope = _brand_scope(user_id, brand_id)

    from datetime import timedelta
    import asyncio as _asyncio
    import httpx as _httpx

    try:
        date_filter = datetime.utcnow() - timedelta(days=days)

        # Fetch published drafts for the ACTIVE BRAND only
        all_published = await db["content_drafts"].find({
            **_brand_scope(user_id, brand_id),
            "status": "published",
        }).sort("published_date", -1).to_list(length=200)

        def _is_recent(d):
            pd = d.get("published_date")
            if pd is None:
                return False
            if isinstance(pd, datetime):
                return pd.replace(tzinfo=None) >= date_filter
            try:
                from dateutil.parser import parse as _dp
                return _dp(str(pd)).replace(tzinfo=None) >= date_filter
            except Exception:
                return True

        published = [d for d in all_published if _is_recent(d)]

        # Only what is connected right now: the Connected Accounts page's own list is the source of
        # truth, so a platform / account that was disconnected (or never connected here) leaves no
        # trace in the totals, the breakdowns or the top posts. If that list cannot be read, show
        # everything rather than hide real data on a transient error.
        def _norm_platform(pl):
            pl = (pl or "").lower()
            return "x" if pl == "twitter" else pl

        connected_by_platform = None
        try:
            _conn_res = await SocialAccountService.get_user_connections(db, user_id, brand_id)
            if _conn_res.get("status"):
                connected_by_platform = {
                    _norm_platform(pl): accs
                    for pl, accs in ((_conn_res.get("responseData") or {}).get("connections") or {}).items()
                    if accs
                }
        except Exception as _cn_err:
            print(f"⚠️ performance: could not read connected accounts, not filtering: {_cn_err}", flush=True)
        if connected_by_platform is not None:
            published = [d for d in published if _norm_platform(d.get("platform")) in connected_by_platform]

        if not published:
            return UriResponse.get_single_data_response("performance", {
                "has_data": False,
                "total_published": 0,
                "date_range_days": days,
                "summary": {},
                "by_platform": {},
                "top_posts": [],
            })

        # Load direct connections — for platform routing
        direct_conns = await db["social_connections"].find(
            {**_conn_scope, "connected_via": {"$ne": "outstand"}},
            {"_id": 0, "platform": 1, "connected_via": 1, "page_access_token": 1,
             "ig_user_id": 1, "linkedin_access_token": 1},
        ).to_list(length=20)
        direct_conn_map = {c["platform"]: c for c in direct_conns}

        # Load ANY Instagram connection that has a page_access_token (incl. Outstand-linked)
        # so we can look up media from Instagram even for Outstand-published posts.
        # Every Instagram account connected to this brand, not just the first: a post is read with
        # the token of the account it was published from, so a second account needs its own.
        all_ig_conns = await db["social_connections"].find(
            {**_conn_scope, "platform": "instagram", "page_access_token": {"$exists": True}},
            {"_id": 0, "ig_user_id": 1, "page_access_token": 1, "username": 1, "account_name": 1, "page_name": 1},
        ).to_list(length=20)
        ig_conns = [c for c in all_ig_conns if c.get("ig_user_id") and c.get("page_access_token")]
        ig_direct = ig_conns[0] if ig_conns else None

        # Load Facebook direct connection for per-post analytics (same pattern as ig_direct)
        all_fb_conns = await db["social_connections"].find(
            {**_conn_scope, "platform": "facebook", "page_access_token": {"$exists": True}},
            {"_id": 0, "page_id": 1, "page_access_token": 1, "account_name": 1, "page_name": 1},
        ).to_list(length=20)
        fb_conns = [c for c in all_fb_conns if c.get("page_id") and c.get("page_access_token")]
        fb_direct = fb_conns[0] if fb_conns else None

        def _acct(conn, platform):
            """Which connected account a post's numbers came from."""
            if platform == "instagram":
                return {"account_id": conn.get("ig_user_id"),
                        "account_name": conn.get("username") or conn.get("account_name") or conn.get("page_name")}
            if platform == "facebook":
                return {"account_id": conn.get("page_id"),
                        "account_name": conn.get("account_name") or conn.get("page_name")}
            return {"account_id": conn.get("id"), "account_name": conn.get("account_name") or conn.get("username")}

        outstand = OutstandService()
        _graph_base = f"https://graph.facebook.com/{settings.FACEBOOK_API_VERSION}"

        async def _fetch_instagram_by_timestamp(draft, conn):
            """Find a published IG post by matching the draft's published_date to media timestamps.
            Used for Outstand posts where platform_post_id is an Outstand UUID, not an IG media ID."""
            ig_user_id = conn.get("ig_user_id")
            token = conn.get("page_access_token")
            pub_date = draft.get("published_date")
            if not ig_user_id or not token or not pub_date:
                return None
            try:
                from dateutil.parser import parse as _dp
                pub_dt = _dp(str(pub_date)) if isinstance(pub_date, str) else pub_date
                pub_dt = pub_dt.replace(tzinfo=None)
            except Exception:
                return None
            try:
                async with _httpx.AsyncClient(timeout=20) as _c:
                    media_resp = await _c.get(
                        f"{_graph_base}/{ig_user_id}/media",
                        params={"fields": "id,timestamp,like_count,comments_count,media_type,media_product_type", "limit": 100, "access_token": token},
                    )
                    media_list = media_resp.json().get("data", [])

                    best_match = None
                    best_diff = float("inf")
                    for m in media_list:
                        try:
                            m_dt = _dp(m["timestamp"]).replace(tzinfo=None)
                            diff = abs((pub_dt - m_dt).total_seconds())
                            if diff < 3600 and diff < best_diff:  # within 1 hour
                                best_diff = diff
                                best_match = m
                        except Exception:
                            pass

                    if not best_match:
                        return None

                    media_id = best_match["id"]
                    from app.agents.social_media_manager.services import direct_analytics as _da
                    ins = await _da.instagram_media_insights(_c, _graph_base, media_id, token)
                    views, reach, saves, shares = ins["views"], ins["reach"], ins["saves"], ins["shares"]
                    impressions = views or reach

                    likes = best_match.get("like_count", 0)
                    comments = best_match.get("comments_count", 0)
                    effective_reach = reach or impressions
                    print(f"[IG timestamp match] draft={draft.get('id')} media_id={media_id} diff={best_diff:.0f}s views={views} reach={reach}")
                    return {
                        "draft_id": draft.get("id"),
                        "platform_post_id": media_id,
                        "platform": "instagram",
                        "content_preview": (draft.get("content") or "")[:120],
                        "published_at": draft.get("published_date", ""),
                        "image_url": draft.get("image_url"),
                        "likes": likes,
                        "comments": comments,
                        "shares": shares,
                        "saves": saves,
                        "views": views,
                        "impressions": impressions,
                        "reach": reach,
                        "engagement_rate": round(((likes + comments + shares) / effective_reach) * 100, 2) if effective_reach else None,
                    }
            except Exception as e:
                print(f"⚠️ Instagram timestamp lookup failed: {e}")
                return None

        async def _fetch_facebook_by_timestamp(draft, conn):
            """Find a published Facebook post by matching the draft's published_date to page post timestamps.
            Used for Outstand posts where platform_post_id is an Outstand UUID, not a FB post ID."""
            page_id = conn.get("page_id")
            token = conn.get("page_access_token")
            pub_date = draft.get("published_date")
            if not page_id or not token or not pub_date:
                return None
            try:
                from dateutil.parser import parse as _dp
                pub_dt = _dp(str(pub_date)) if isinstance(pub_date, str) else pub_date
                pub_dt = pub_dt.replace(tzinfo=None)
            except Exception:
                return None
            try:
                async with _httpx.AsyncClient(timeout=20) as _c:
                    posts_resp = await _c.get(
                        f"{_graph_base}/{page_id}/posts",
                        params={
                            "fields": "id,created_time,reactions.summary(total_count),comments.summary(total_count),shares",
                            "limit": 100,
                            "access_token": token,
                        },
                    )
                    posts_data = posts_resp.json().get("data", [])

                    best_match = None
                    best_diff = float("inf")
                    for p in posts_data:
                        try:
                            p_dt = _dp(p["created_time"]).replace(tzinfo=None)
                            diff = abs((pub_dt - p_dt).total_seconds())
                            if diff < 3600 and diff < best_diff:
                                best_diff = diff
                                best_match = p
                        except Exception:
                            pass

                    if not best_match:
                        return None

                    fb_post_id = best_match["id"]
                    likes = (best_match.get("reactions") or {}).get("summary", {}).get("total_count", 0)
                    comments = (best_match.get("comments") or {}).get("summary", {}).get("total_count", 0)
                    shares = (best_match.get("shares") or {}).get("count", 0)

                    from app.agents.social_media_manager.services import direct_analytics as _da
                    fb_ins = await _da.facebook_post_insights(_c, _graph_base, fb_post_id, token)
                    impressions, reach = fb_ins["views"], fb_ins["reach"]

                    effective = reach or impressions or 1
                    print(f"[FB timestamp match] draft={draft.get('id')} post_id={fb_post_id} diff={best_diff:.0f}s imp={impressions} reach={reach}")
                    return {
                        "draft_id": draft.get("id"),
                        "platform_post_id": fb_post_id,
                        "platform": "facebook",
                        "content_preview": (draft.get("content") or "")[:120],
                        "published_at": draft.get("published_date", ""),
                        "image_url": draft.get("image_url"),
                        "likes": likes,
                        "comments": comments,
                        "shares": shares,
                        "views": impressions,
                        "impressions": impressions,
                        "reach": reach,
                        "engagement_rate": round(((likes + comments + shares) / effective) * 100, 2) if effective else None,
                    }
            except Exception as e:
                print(f"⚠️ Facebook timestamp lookup failed: {e}")
                return None

        async def _fetch_instagram_direct(draft, conn):
            media_id = draft.get("platform_post_id")
            token = conn.get("page_access_token")
            if not media_id or not token:
                return None
            try:
                async with _httpx.AsyncClient(timeout=20) as _c:
                    media_resp = await _c.get(
                        f"{_graph_base}/{media_id}",
                        params={"fields": "like_count,comments_count,timestamp,media_type,media_product_type", "access_token": token},
                    )
                    media_data = media_resp.json()
                    if "error" in media_data:
                        print(f"⚠️ IG media fetch error for {media_id}: {media_data['error'].get('message')}")
                        return None

                    from app.agents.social_media_manager.services import direct_analytics as _da
                    ins = await _da.instagram_media_insights(_c, _graph_base, media_id, token)
                    views, reach, saves, shares = ins["views"], ins["reach"], ins["saves"], ins["shares"]
                    # Instagram retired per-media "impressions"; "views" is its replacement.
                    impressions = views or reach

                likes = media_data.get("like_count", 0)
                comments = media_data.get("comments_count", 0)
                effective_reach = reach or impressions
                # Engagement rate is only meaningful when we have reach/impressions.
                # Return null when unavailable so the frontend shows "N/A" not "0%".
                if effective_reach:
                    eng_rate = round(((likes + comments + shares) / effective_reach) * 100, 2)
                else:
                    eng_rate = None
                return {
                    "draft_id": draft.get("id"),
                    "platform_post_id": media_id,
                    "platform": "instagram",
                    "content_preview": (draft.get("content") or "")[:120],
                    "published_at": draft.get("published_date", ""),
                    "image_url": draft.get("image_url"),
                    "likes": likes,
                    "comments": comments,
                    "shares": shares,
                    "saves": saves,
                    "views": views,
                    "impressions": impressions,
                    "reach": reach,
                    "engagement_rate": eng_rate,
                    "insights_available": effective_reach > 0,
                }
            except Exception as e:
                print(f"⚠️ Instagram direct analytics failed for {media_id}: {e}")
                return None

        async def _analytics_fallback(draft):
            """Read stored content_analytics as fallback when live API isn't available.
            Always returns a result (with 0s if no stored data) so every published post
            is counted in the by_platform breakdown."""
            draft_id = draft.get("id")
            if not draft_id:
                return None
            ana = await db["content_analytics"].find_one({"draft_id": draft_id})
            likes       = int((ana or {}).get("likes", 0) or 0)
            comments    = int((ana or {}).get("comments", 0) or 0)
            shares      = int((ana or {}).get("shares", 0) or 0)
            impressions = int((ana or {}).get("impressions", 0) or 0)
            views       = int((ana or {}).get("views", 0) or 0)
            reach       = int((ana or {}).get("reach", 0) or 0)
            effective   = impressions or reach or 0
            platform    = (ana or {}).get("platform") or draft.get("platform", "unknown")
            return {
                "draft_id": draft_id,
                "platform_post_id": draft.get("platform_post_id") or "",
                "platform": platform,
                "content_preview": (draft.get("content") or "")[:120],
                "published_at": draft.get("published_date", ""),
                "image_url": draft.get("image_url"),
                "likes": likes,
                "comments": comments,
                "shares": shares,
                "views": views,
                "impressions": impressions,
                "reach": reach,
                "engagement_rate": round(((likes + comments) / effective) * 100, 2) if effective else None,
            }

        import re as _re
        from app.agents.social_media_manager.services import direct_analytics as _da
        from app.agents.social_media_manager.services import tiktok_direct_service as _ttd

        async def _fetch_facebook_direct(draft, conn):
            """A Page post published straight through the Graph API: its id is "{page}_{post}",
            so read it directly instead of matching by time."""
            post_id = draft.get("platform_post_id")
            token = conn.get("page_access_token")
            if not post_id or not token:
                return None
            try:
                async with _httpx.AsyncClient(timeout=20) as _c:
                    post_resp = await _c.get(
                        f"{_graph_base}/{post_id}",
                        params={
                            "fields": "reactions.summary(total_count),comments.summary(total_count),shares",
                            "access_token": token,
                        },
                    )
                    post = post_resp.json()
                    if "error" in post:
                        print(f"⚠️ FB post fetch error for {post_id}: {post['error'].get('message')}")
                        return None
                    likes = (post.get("reactions") or {}).get("summary", {}).get("total_count", 0)
                    comments = (post.get("comments") or {}).get("summary", {}).get("total_count", 0)
                    shares = (post.get("shares") or {}).get("count", 0)
                    ins = await _da.facebook_post_insights(_c, _graph_base, post_id, token)
                impressions, reach = ins["views"], ins["reach"]
                effective = reach or impressions
                return {
                    "draft_id": draft.get("id"),
                    "platform_post_id": post_id,
                    "platform": "facebook",
                    "content_preview": (draft.get("content") or "")[:120],
                    "published_at": draft.get("published_date", ""),
                    "image_url": draft.get("image_url"),
                    "likes": likes,
                    "comments": comments,
                    "shares": shares,
                    "clicks": ins["clicks"],
                    "views": impressions,
                    "impressions": impressions,
                    "reach": reach,
                    "engagement_rate": round(((likes + comments + shares) / effective) * 100, 2) if effective else None,
                    "insights_available": effective > 0,
                }
            except Exception as e:
                print(f"⚠️ Facebook direct analytics failed for {post_id}: {e}")
                return None

        # TikTok published straight through the Content Posting API is stored under TikTok's
        # publish_id, not the video id, so read the account's recent videos once and match each
        # draft to its video. A connection made before the read scopes were requested cannot
        # be read at all — say so, rather than quietly showing zeros.
        notices: list = []
        tt_video_map: dict = {}   # draft id -> (TikTok video, the connection it was found on)
        tt_drafts = [d for d in published if d.get("platform") == "tiktok"]
        if tt_drafts:
            try:
                tt_conns = await db["social_connections"].find(
                    {**_conn_scope, "platform": "tiktok", "connected_via": "tiktok_direct_oauth",
                     "connection_status": "active"},
                    {"_id": 0},
                ).to_list(length=20)
                if any(not _ttd.has_analytics_scopes(c) for c in tt_conns):
                    notices.append({
                        "platform": "tiktok",
                        "code": "reconnect_for_analytics",
                        "message": "Reconnect TikTok in Connected Accounts to see views, likes, comments and shares for your TikTok posts.",
                    })
                unmatched = list(tt_drafts)
                for tt_conn in [c for c in tt_conns if _ttd.has_analytics_scopes(c)]:
                    if not unmatched:
                        break
                    try:
                        tt_token = await _ttd.get_valid_tiktok_access_token(db, tt_conn)
                        tt_videos = await _ttd.list_videos(tt_token, 100)
                    except Exception as _tt_conn_err:
                        print(f"⚠️ TikTok direct analytics failed for {tt_conn.get('id')} (non-fatal): {_tt_conn_err}", flush=True)
                        continue
                    found = _da.match_tiktok_videos(unmatched, tt_videos)
                    for draft_id, video in found.items():
                        tt_video_map[draft_id] = (video, tt_conn)
                    unmatched = [d for d in unmatched if d.get("id") not in found]
                    print(f"[TikTok direct] {tt_conn.get('id')}: {len(tt_videos)} videos listed, {len(found)} drafts matched", flush=True)
            except Exception as _tt_err:
                print(f"⚠️ TikTok direct analytics failed (non-fatal): {_tt_err}", flush=True)

        async def _fetch(draft):
            post_id = draft.get("platform_post_id")
            platform = draft.get("platform", "unknown")
            # Outstand stores the NATIVE social media ID as platform_post_id (e.g. Instagram
            # media IDs are 15-18 digit numbers).  Outstand's own internal post IDs are short
            # base64 strings (EgFFA, ZxDCu) or LinkedIn URNs.
            # Route numeric IG IDs directly to Instagram Graph API — Outstand analytics fails on them.
            is_ig_media_id = bool(post_id and platform == "instagram" and _re.match(r'^\d{15,}$', str(post_id)))
            # "queued" means Outstand accepted the post and will publish it (or already has).
            # Treat queued + any publish_response as an Outstand-routed post.
            is_outstand_post = bool(
                draft.get("outstand_post_status")  # "queued", "published", etc.
                or draft.get("publish_response")
                or (post_id and isinstance(post_id, str) and post_id.startswith("urn:li:"))  # LinkedIn URN
            )

            live_result = None
            print(f"[_fetch] platform={platform} post_id={repr(post_id)} is_ig={is_ig_media_id} is_outstand={is_outstand_post}", flush=True)

            # Strategy 1: real Instagram media ID — use Graph API directly.
            # Always run this when post_id looks like a real IG media ID (15+ digits),
            # regardless of outstand_post_status — Outstand queues real IG media IDs too.
            if post_id and platform == "instagram" and is_ig_media_id:
                for conn in (ig_conns or [c for c in [direct_conn_map.get(platform)] if c]):
                    if not conn.get("page_access_token"):
                        continue
                    live_result = await _fetch_instagram_direct(draft, conn)
                    if live_result:
                        live_result.update(_acct(conn, "instagram"))
                        break

            # Strategy 1b: Facebook Page post id ("{page}_{post}") — read it directly from Graph.
            if live_result is None and platform == "facebook" and fb_conns and post_id \
                    and _re.match(r'^\d+_\d+$', str(post_id)):
                # The id starts with the Page it was posted on — try that Page first.
                _page_of_post = str(post_id).split("_", 1)[0]
                for conn in sorted(fb_conns, key=lambda c: str(c.get("page_id")) != _page_of_post):
                    live_result = await _fetch_facebook_direct(draft, conn)
                    if live_result:
                        live_result.update(_acct(conn, "facebook"))
                        break

            # Strategy 1c: TikTok direct — the video matched from the account's video list.
            if live_result is None and platform == "tiktok" and draft.get("id") in tt_video_map:
                _tt_video, _tt_conn = tt_video_map[draft["id"]]
                live_result = {
                    "draft_id": draft.get("id"),
                    "platform_post_id": _tt_video.get("id") or post_id or "",
                    "platform": "tiktok",
                    "content_preview": (draft.get("content") or "")[:120],
                    "published_at": draft.get("published_date", ""),
                    "image_url": draft.get("image_url") or _tt_video.get("cover_image_url"),
                    **_da.tiktok_post_metrics(_tt_video),
                    **_acct(_tt_conn, "tiktok"),
                    "insights_available": True,
                }

            # Strategy 2: Outstand-published post — get what Outstand has (likes/comments)
            if live_result is None and post_id and is_outstand_post and not str(post_id).startswith("urn:li:"):
                # Pre-check: if Outstand says the post failed to publish, skip analytics
                # and mark the result so the frontend can surface the failure.
                try:
                    post_status_data = await outstand.get_post(post_id)
                    outstand_post = post_status_data.get("post", {})
                    _outstand_containers = outstand_post.get("socialAccounts") or []
                    _any_failed = any(c.get("status") == "failed" for c in _outstand_containers)
                    if _any_failed and not outstand_post.get("publishedAt"):
                        _err = next((c.get("error") for c in _outstand_containers if c.get("status") == "failed"), "")
                        print(f"[Outstand] post {post_id} failed to publish: {_err[:120]}")
                        return {
                            "draft_id": draft.get("id"),
                            "platform_post_id": post_id,
                            "platform": platform,
                            "content_preview": (draft.get("content") or "")[:120],
                            "published_at": draft.get("published_date", ""),
                            "image_url": draft.get("image_url"),
                            "likes": 0, "comments": 0, "shares": 0,
                            "views": 0, "impressions": 0, "reach": 0,
                            "engagement_rate": None,
                            "publish_failed": True,
                            "publish_error": _err[:200] if _err else "Post failed to publish",
                        }
                except Exception:
                    pass  # non-critical — continue to analytics fetch
                try:
                    data = await outstand.get_post_analytics(post_id)
                    agg = data.get("aggregated_metrics") or {}
                    by_account = data.get("metrics_by_account") or []
                    # Log the full response so we can see what fields Outstand actually returns
                    print(f"[Outstand analytics] post_id={post_id} agg_keys={list(agg.keys())} agg={agg}")
                    if by_account:
                        print(f"[Outstand by_account] sample={by_account[0]}")
                    network = by_account[0]["social_account"]["network"] if by_account else platform

                    # Try multiple field name variants — Outstand may differ by plan/version
                    def _pick(*keys):
                        for k in keys:
                            v = agg.get(k)
                            if v:
                                return int(v)
                        # Also check per-account metrics
                        for acc in by_account:
                            m = acc.get("metrics") or acc.get("aggregated_metrics") or {}
                            for k in keys:
                                v = m.get(k)
                                if v:
                                    return int(v)
                        return 0

                    _os_acct = (by_account[0].get("social_account") or {}) if by_account else {}
                    live_result = {
                        "account_id": _os_acct.get("id"),
                        "account_name": _os_acct.get("username") or _os_acct.get("nickname"),
                        "draft_id": draft.get("id"),
                        "platform_post_id": post_id,
                        "platform": network or platform,
                        "content_preview": (draft.get("content") or "")[:120],
                        "published_at": draft.get("published_date", ""),
                        "image_url": draft.get("image_url"),
                        "likes":       _pick("total_likes", "likes", "reactions_count"),
                        "comments":    _pick("total_comments", "comments", "comments_count"),
                        "shares":      _pick("total_shares", "shares", "reposts"),
                        "views":       _pick("total_views", "views", "video_views", "plays"),
                        "impressions": _pick("total_impressions", "impressions", "total_reach", "reach"),
                        "reach":       _pick("total_reach", "reach", "unique_reach"),
                        "engagement_rate": round(agg.get("average_engagement_rate", 0) * 100, 2),
                    }
                    print(f"[Outstand analytics mapped] likes={live_result['likes']} imp={live_result['impressions']} reach={live_result['reach']}")
                except Exception as e:
                    print(f"⚠️ Outstand analytics failed for post {post_id}: {e}")

            # Strategy 2b: LinkedIn URN — query LinkedIn socialActions API directly
            if live_result is None and platform == "linkedin" and post_id and str(post_id).startswith("urn:li:"):
                li_conn = direct_conn_map.get("linkedin")
                if not li_conn:
                    li_conn_raw = await db["social_connections"].find_one(
                        {"user_id": user_id, "platform": "linkedin", "connection_status": "active"},
                        {"_id": 0, "linkedin_access_token": 1},
                    )
                    li_conn = li_conn_raw
                if li_conn and li_conn.get("linkedin_access_token"):
                    try:
                        from app.agents.social_media_manager.services.linkedin_direct_service import LinkedInDirectService
                        _li_svc = LinkedInDirectService()
                        sa = await _li_svc.get_post_social_actions(li_conn["linkedin_access_token"], post_id)
                        likes = sa.get("likes", 0)
                        comments = sa.get("comments", 0)
                        print(f"[LinkedIn direct] urn={post_id} likes={likes} comments={comments}", flush=True)
                        live_result = {
                            "draft_id": draft.get("id"),
                            "platform_post_id": post_id,
                            "platform": "linkedin",
                            "content_preview": (draft.get("content") or "")[:120],
                            "published_at": draft.get("published_date", ""),
                            "image_url": draft.get("image_url"),
                            "likes": likes,
                            "comments": comments,
                            "shares": 0,
                            "views": 0,
                            "impressions": 0,
                            "reach": 0,
                            "engagement_rate": None,
                        }
                    except Exception as _li_err:
                        print(f"⚠️ LinkedIn direct analytics failed for {post_id}: {_li_err}", flush=True)

            # Strategy 3: Instagram timestamp lookup — fills in impressions/reach that
            # Outstand doesn't sync, by finding the actual IG media via published_date.
            if platform == "instagram" and ig_conns:
                needs_impressions = live_result is None or (live_result.get("impressions") or 0) == 0
                if needs_impressions:
                    ts_result = None
                    for conn in ig_conns:
                        ts_result = await _fetch_instagram_by_timestamp(draft, conn)
                        if ts_result:
                            ts_result.update(_acct(conn, "instagram"))
                            break
                    if ts_result:
                        if live_result:
                            # Merge: keep Outstand engagement counts, use IG for impressions/reach
                            live_result["impressions"] = ts_result["impressions"]
                            live_result["reach"] = ts_result.get("reach", 0)
                            live_result["views"] = ts_result.get("views", 0)
                            live_result["saves"] = ts_result.get("saves", 0)
                            live_result.update({k: ts_result[k] for k in ("account_id", "account_name") if ts_result.get(k)})
                            if not live_result.get("shares"):
                                live_result["shares"] = ts_result.get("shares", 0)
                            # Use IG likes/comments if Outstand had none
                            if not live_result.get("likes"):
                                live_result["likes"] = ts_result.get("likes", 0)
                            if not live_result.get("comments"):
                                live_result["comments"] = ts_result.get("comments", 0)
                            effective = live_result["impressions"] or live_result["reach"] or 1
                            live_result["engagement_rate"] = round(
                                ((live_result["likes"] + live_result["comments"]) / effective) * 100, 2
                            )
                        else:
                            live_result = ts_result

            # Strategy 3b: Facebook timestamp lookup — same pattern as Instagram above.
            if platform == "facebook" and fb_conns:
                needs_fb_metrics = live_result is None or (live_result.get("impressions") or 0) == 0
                if needs_fb_metrics:
                    ts_result = None
                    for conn in fb_conns:
                        ts_result = await _fetch_facebook_by_timestamp(draft, conn)
                        if ts_result:
                            ts_result.update(_acct(conn, "facebook"))
                            break
                    if ts_result:
                        if live_result:
                            live_result["impressions"] = ts_result["impressions"]
                            live_result["reach"] = ts_result.get("reach", 0)
                            live_result["views"] = ts_result.get("impressions", 0)
                            live_result.update({k: ts_result[k] for k in ("account_id", "account_name") if ts_result.get(k)})
                            if not live_result.get("likes"):
                                live_result["likes"] = ts_result.get("likes", 0)
                            if not live_result.get("comments"):
                                live_result["comments"] = ts_result.get("comments", 0)
                            if not live_result.get("shares"):
                                live_result["shares"] = ts_result.get("shares", 0)
                            effective = live_result["impressions"] or live_result["reach"] or 1
                            live_result["engagement_rate"] = round(
                                ((live_result["likes"] + live_result["comments"] + live_result["shares"]) / effective) * 100, 2
                            )
                        else:
                            live_result = ts_result

            # Fall back to content_analytics when live API not available
            return live_result or await _analytics_fallback(draft)

        results = await _asyncio.gather(*[_fetch(d) for d in published])
        posts = [r for r in results if r is not None]

        # Persist fetched analytics so PerformanceAnalyticsService has real data
        if posts:
            import asyncio as _aio
            async def _persist(post):
                try:
                    await db["content_analytics"].update_one(
                        {"draft_id": post["draft_id"]},
                        {"$set": {
                            "draft_id": post["draft_id"],
                            "likes": post.get("likes", 0),
                            "comments": post.get("comments", 0),
                            "shares": post.get("shares", 0),
                            "views": post.get("views", 0),
                            "impressions": post.get("impressions", 0),
                            "reach": post.get("reach", 0),
                            "engagement_rate": post.get("engagement_rate", 0),
                            "platform": post.get("platform", ""),
                            "updated_at": datetime.utcnow(),
                        }},
                        upsert=True,
                    )
                except Exception:
                    pass
            _aio.ensure_future(_aio.gather(*[_persist(p) for p in posts]))

        # Aggregate summary
        def _sum(key): return sum(p.get(key, 0) or 0 for p in posts)

        def _build_insights_note(post_list):
            platforms = {p.get("platform") for p in post_list}
            if platforms == {"linkedin"} or platforms == {"linkedin", None}:
                return (
                    "LinkedIn's standard API does not provide impressions or engagement stats "
                    "for personal profiles. Upgrade to LinkedIn Marketing API for full analytics."
                )
            if "instagram" in platforms:
                return (
                    "Impressions and reach require an Instagram Business or Creator account. "
                    "Go to Instagram → Profile → Edit Profile → Switch to Professional Account."
                )
            return "Analytics will appear here once your posts have been live for at least 24 hours."
        total_posts = len(posts)
        insights_available = any(p.get("insights_available") or (p.get("impressions") or 0) > 0 for p in posts)
        summary = {
            "total_posts": total_posts,
            "total_impressions": _sum("impressions"),
            "total_reach": _sum("reach"),
            "total_likes": _sum("likes"),
            "total_comments": _sum("comments"),
            "total_shares": _sum("shares"),
            "total_views": _sum("views"),
            "total_saves": _sum("saves"),
            "avg_engagement_rate": round(
                sum(p.get("engagement_rate", 0) or 0 for p in posts) / total_posts, 2
            ) if total_posts else 0,
            "insights_available": insights_available,
            "insights_note": None if insights_available else _build_insights_note(posts),
        }

        # Per-platform breakdown
        by_platform: dict = {}
        for p in posts:
            pl = p["platform"]
            if pl not in by_platform:
                by_platform[pl] = {"posts": 0, "impressions": 0, "reach": 0, "views": 0, "likes": 0, "comments": 0, "shares": 0, "saves": 0, "engagement_rate_sum": 0}
            by_platform[pl]["posts"] += 1
            for k in ("impressions", "reach", "views", "likes", "comments", "shares", "saves"):
                by_platform[pl][k] += p.get(k, 0) or 0
            by_platform[pl]["engagement_rate_sum"] += p.get("engagement_rate", 0) or 0
        for pl, data in by_platform.items():
            n = data["posts"]
            data["avg_engagement_rate"] = round(data.pop("engagement_rate_sum") / n, 2) if n else 0

        # Per-account breakdown — every connected account of the brand appears, including ones with
        # no posts in the range. A post is attributed to the account its numbers were read from;
        # one that could not be (analytics read from a stored copy) goes to the platform's only
        # account when there is exactly one, and otherwise stays "unattributed" rather than guessed.
        _social_platforms = ("instagram", "facebook", "tiktok", "x", "twitter", "youtube", "threads", "bluesky", "pinterest")
        def _account_key(platform, value):
            """Facebook direct ids are "fb_<page id>" while posts carry the bare page id."""
            value = str(value)
            return value[3:] if platform == "facebook" and value.startswith("fb_") else value

        # One canonical id per connected account, and every other id it is known by (an account
        # can carry an Instagram / Page id, an Outstand id and a local id) pointing back to it.
        accounts_by_platform: dict = {}   # platform -> {canonical id: name}
        alias_to_account: dict = {}       # platform -> {any id: canonical id}
        for pl, accs in (connected_by_platform or {}).items():
            if pl not in _social_platforms:
                continue
            for a in accs:
                keys = [_account_key(pl, k) for k in (a.get("ig_user_id"), a.get("outstand_account_id"), a.get("id")) if k]
                if not keys:
                    continue
                accounts_by_platform.setdefault(pl, {})[keys[0]] = (
                    a.get("username") or a.get("account_name") or a.get("page_name") or pl
                )
                for k in keys:
                    alias_to_account.setdefault(pl, {})[k] = keys[0]

        by_account: dict = {}

        def _bucket(platform, account_id, account_name):
            key = f"{platform}:{account_id or 'unattributed'}"
            if key not in by_account:
                by_account[key] = {
                    "account_id": account_id, "platform": platform, "account_name": account_name,
                    "posts": 0, "impressions": 0, "reach": 0, "views": 0, "likes": 0,
                    "comments": 0, "shares": 0, "saves": 0, "engagement_rate_sum": 0,
                }
            return by_account[key]

        for pl, accts in accounts_by_platform.items():
            for aid, name in accts.items():
                _bucket(pl, aid, name)
        for p in posts:
            pl = _norm_platform(p.get("platform"))
            known = accounts_by_platform.get(pl, {})
            aid = alias_to_account.get(pl, {}).get(_account_key(pl, p["account_id"])) if p.get("account_id") else None
            if not aid and p.get("account_name"):
                # an id from a system we don't list it under — match the account by name
                aid = next((k for k, n in known.items() if n.lower() == str(p["account_name"]).lower()), None)
            if not aid and len(known) == 1:
                aid = next(iter(known))
            if aid:
                name = known[aid]
            elif len(known) > 1:
                name = f"{pl} (account not recorded)"
            else:
                continue   # nothing connected on this platform — not shown
            b = _bucket(pl, aid, name)
            b["posts"] += 1
            for k in ("impressions", "reach", "views", "likes", "comments", "shares", "saves"):
                b[k] += p.get(k, 0) or 0
            b["engagement_rate_sum"] += p.get("engagement_rate", 0) or 0
        by_account_list = []
        for b in by_account.values():
            n = b["posts"]
            b["avg_engagement_rate"] = round(b.pop("engagement_rate_sum") / n, 2) if n else 0
            if n or b["account_id"]:   # an unattributed bucket with no posts is just noise
                by_account_list.append(b)
        by_account_list.sort(key=lambda b: (b["platform"], -b["posts"]))

        # Top posts by impressions
        top_posts = sorted(posts, key=lambda x: x.get("impressions", 0), reverse=True)[:10]

        return UriResponse.get_single_data_response("performance", {
            "has_data": True,
            "total_published": len(published),
            "date_range_days": days,
            "summary": summary,
            "by_platform": by_platform,
            "by_account": by_account_list,
            "top_posts": top_posts,
            "notices": notices,
        })

    except Exception as e:
        import traceback
        print(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/account-metrics")
async def get_account_metrics(
    days: int = 30,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """
    Fetch account-level metrics (followers, engagement totals) for the active brand's
    connected social accounts via Outstand.
    """
    user_id = ctx["user_id"]
    brand_id = ctx["brand_id"]
    # Outstand tenant = brand_id for agency brands, user_id for personal brand
    from app.models.brand_account import BrandAccount as _BA
    _outstand_tenant = brand_id if brand_id and brand_id != _BA.personal_brand_id(user_id) else user_id
    _conn_scope = _brand_scope(user_id, brand_id)

    import asyncio as _asyncio
    import time as _time
    import httpx as _httpx
    from datetime import timedelta

    try:
        outstand = OutstandService()
        until_ts = int(_time.time())
        since_ts = int((datetime.utcnow() - timedelta(days=days)).timestamp())

        # ── Outstand accounts (scoped to this brand's tenant) ─────────────────
        try:
            result = await outstand.list_accounts(tenant_id=_outstand_tenant)
            outstand_accounts = result.get("data", [])
        except Exception as _os_err:
            print(f"⚠️ Outstand list_accounts failed in account-metrics (non-fatal): {_os_err}")
            outstand_accounts = []

        # Accounts the user explicitly disconnected stay out even if Outstand still lists them
        # (the same record the Connected Accounts page filters on).
        _is_personal = (not brand_id) or brand_id == _BA.personal_brand_id(user_id)
        _tombstone_scope = {"user_id": user_id} if _is_personal else {"brand_id": brand_id}
        _disconnected_ids = {
            d["outstand_account_id"]
            async for d in db["disconnected_accounts"].find(_tombstone_scope, {"outstand_account_id": 1})
        }
        outstand_accounts = [a for a in outstand_accounts if a.get("id") not in _disconnected_ids]

        async def _fetch_outstand_metrics(acc):
            account_id = acc.get("id")
            if not account_id:
                return None
            try:
                data = await outstand.get_account_metrics(account_id, since=since_ts, until=until_ts)
                m = data.get("data", {})
                eng = m.get("engagement")
                period = m.get("period") or {}
                ps = m.get("platform_specific") or {}
                return {
                    "account_id": account_id,
                    "network": acc.get("network", "unknown"),
                    "page_name": ps.get("page_name") or acc.get("nickname") or acc.get("username"),
                    "category": ps.get("category"),
                    "followers_count": m.get("followers_count") or ps.get("followers_count") or ps.get("fan_count") or 0,
                    "following_count": m.get("following_count"),
                    "posts_count": m.get("posts_count"),
                    "engagement": {
                        "views": eng.get("views", 0),
                        "likes": eng.get("likes", 0),
                        "comments": eng.get("comments", 0),
                        "shares": eng.get("shares", 0),
                        "reposts": eng.get("reposts", 0),
                        "quotes": eng.get("quotes", 0),
                    } if eng else None,
                    "engagement_note": period.get("note"),
                    "platform_specific": ps,
                    "period": {"since": since_ts, "until": until_ts},
                }
            except Exception as e:
                print(f"⚠️ Outstand account metrics failed for {account_id}: {e}")
                return None

        # ── Direct (non-Outstand) connections scoped to active brand ──────────
        direct_conns = await db["social_connections"].find(
            {**_conn_scope, "connected_via": {"$ne": "outstand"}, "connection_status": "active"},
            {"_id": 0, "id": 1, "platform": 1, "connected_via": 1, "connection_status": 1,
             "page_access_token": 1, "ig_user_id": 1, "page_name": 1, "page_id": 1, "account_name": 1,
             "profile_picture_url": 1},
        ).to_list(length=20)

        _graph_base = f"https://graph.facebook.com/{settings.FACEBOOK_API_VERSION}"

        async def _fetch_instagram_direct_metrics(conn):
            ig_user_id = conn.get("ig_user_id")
            token = conn.get("page_access_token")
            if not ig_user_id or not token:
                return None
            try:
                async with _httpx.AsyncClient(timeout=20) as _c:
                    profile_resp = await _c.get(
                        f"{_graph_base}/{ig_user_id}",
                        params={"fields": "name,username,followers_count,media_count,biography,profile_picture_url", "access_token": token},
                    )
                    profile = profile_resp.json()
                    if "error" in profile:
                        print(f"⚠️ IG profile fetch error: {profile['error'].get('message')}")
                        return None

                    # Account-level insights — Graph API v21+ rules:
                    #  • views + profile_views: period=day + metric_type=total_value (sums the period)
                    #  • reach: period=day without metric_type (returns daily array we sum)
                    # "views" counts reels + stories + posts, matching Instagram's Professional Dashboard.
                    total_views = total_impressions = total_reach = total_profile_views = 0
                    try:
                        ins_resp = await _c.get(
                            f"{_graph_base}/{ig_user_id}/insights",
                            params={
                                "metric": "views,profile_views",
                                "period": "day",
                                "metric_type": "total_value",
                                "since": since_ts,
                                "until": until_ts,
                                "access_token": token,
                            },
                        )
                        ins_json = ins_resp.json()
                        if ins_json.get("error"):
                            raise ValueError(ins_json["error"].get("message", "unknown error"))
                        for item in ins_json.get("data", []):
                            name = item.get("name", "")
                            val = item.get("total_value", {}).get("value") or 0
                            if name == "views":
                                total_views = val
                            elif name == "profile_views":
                                total_profile_views = val
                        total_impressions = total_views

                        # reach uses a different parameter set — fetch separately
                        reach_resp = await _c.get(
                            f"{_graph_base}/{ig_user_id}/insights",
                            params={
                                "metric": "reach",
                                "period": "day",
                                "since": since_ts,
                                "until": until_ts,
                                "access_token": token,
                            },
                        )
                        for item in reach_resp.json().get("data", []):
                            if item.get("name") == "reach":
                                total_reach = sum(v.get("value", 0) for v in item.get("values", []))

                        print(f"[IG insights v21] user={ig_user_id} views={total_views} reach={total_reach} pv={total_profile_views}")
                    except Exception as ig_ins_err:
                        print(f"⚠️ IG account insights failed: {ig_ins_err}")

                    from app.agents.social_media_manager.services import direct_analytics as _da
                    ig_extras = await _da.instagram_account_extras(_c, _graph_base, ig_user_id, token, since_ts, until_ts)

                    # Aggregate per-post engagement in the period
                    posts_resp = await _c.get(
                        f"{_graph_base}/{ig_user_id}/media",
                        params={"fields": "like_count,comments_count,timestamp,media_type,media_product_type", "limit": 100, "access_token": token},
                    )
                    posts = posts_resp.json().get("data", [])
                    from datetime import timezone as _tz
                    since_dt = datetime.utcfromtimestamp(since_ts).replace(tzinfo=_tz.utc)
                    total_likes = total_comments = 0
                    post_views_sum = 0
                    post_ids_in_period = []
                    for post in posts:
                        try:
                            from datetime import datetime as _dt
                            post_dt = _dt.fromisoformat(post["timestamp"].replace("Z", "+00:00"))
                            if post_dt >= since_dt:
                                total_likes += post.get("like_count", 0)
                                total_comments += post.get("comments_count", 0)
                                post_ids_in_period.append(post.get("id"))
                        except Exception:
                            pass

                    # If Insights API returned 0 impressions, fall back to summing
                    # per-post reach via live IG API calls (same source as Top Posts)
                    if total_impressions == 0 and post_ids_in_period:
                        try:
                            async def _fetch_post_reach(pid):
                                try:
                                    r = await _c.get(
                                        f"{_graph_base}/{pid}/insights",
                                        params={"metric": "reach,total_interactions", "access_token": token},
                                    )
                                    items = r.json().get("data", [])
                                    for item in items:
                                        if item.get("name") == "reach":
                                            vals = item.get("values", [])
                                            return sum(v.get("value", 0) for v in vals) if vals else item.get("total_value", {}).get("value", 0)
                                except Exception:
                                    pass
                                return 0
                            reach_results = await _asyncio.gather(*[_fetch_post_reach(pid) for pid in post_ids_in_period[:20]])
                            post_views_sum = sum(r for r in reach_results if isinstance(r, (int, float)))
                            if post_views_sum:
                                total_impressions = post_views_sum
                                print(f"[IG] Insights API=0 → summed per-post reach: {total_impressions}")
                        except Exception as _fb_err:
                            print(f"[IG] per-post reach fallback failed: {_fb_err}")

                return {
                    "account_id": ig_user_id,
                    "network": "instagram",
                    "page_name": profile.get("name") or profile.get("username") or conn.get("page_name"),
                    "category": None,
                    "followers_count": profile.get("followers_count", 0),
                    "following_count": None,
                    "posts_count": profile.get("media_count"),
                    "engagement": {
                        "views": total_impressions,
                        "likes": total_likes,
                        "comments": total_comments,
                        "shares": ig_extras["shares"],
                        "reposts": 0,
                        "quotes": 0,
                        "reach": total_reach,
                        "profile_views": total_profile_views,
                        "saves": ig_extras["saves"],
                        "accounts_engaged": ig_extras["accounts_engaged"],
                        "profile_link_taps": ig_extras["profile_link_taps"],
                    },
                    "engagement_note": f"Total views (posts + reels + stories) for the last {days} days via Instagram Insights API",
                    "platform_specific": {
                        "username": profile.get("username"),
                        "biography": profile.get("biography"),
                        "profile_picture_url": profile.get("profile_picture_url"),
                        "views": total_views or total_impressions,
                        "reach": total_reach,
                        "profile_views": total_profile_views,
                        "daily_reach": ig_extras["daily_reach"],
                    },
                    "period": {"since": since_ts, "until": until_ts},
                }
            except Exception as e:
                print(f"⚠️ Instagram direct account metrics failed: {e}")
                return None

        # ── LinkedIn direct connections (scoped to active brand) ─────────────
        linkedin_conns = await db["social_connections"].find(
            {**_conn_scope, "platform": "linkedin", "connection_status": "active"},
            {"_id": 0, "linkedin_access_token": 1, "person_urn": 1, "active_author_urn": 1,
             "account_name": 1, "username": 1, "pages": 1, "followers_count": 1},
        ).to_list(length=5)

        async def _fetch_linkedin_direct_metrics(conn):
            access_token = conn.get("linkedin_access_token")
            person_urn = conn.get("active_author_urn") or conn.get("person_urn")
            if not access_token or not person_urn:
                return None
            try:
                from app.agents.social_media_manager.services.linkedin_direct_service import LinkedInDirectService
                svc = LinkedInDirectService()

                # /v2/userinfo works with openid+profile scope (always granted)
                display_name = conn.get("account_name") or conn.get("username") or "LinkedIn"
                needs_reconnect = False
                try:
                    async with _httpx.AsyncClient(timeout=10) as _c:
                        ui = await _c.get("https://api.linkedin.com/v2/userinfo",
                                          headers={"Authorization": f"Bearer {access_token}"})
                        if ui.status_code == 200:
                            display_name = ui.json().get("name") or display_name
                except Exception:
                    pass

                # followers: networkSizes requires r_network (restricted scope) — not available
                # Use cached value from DB if present, otherwise 0
                followers_count = int(conn.get("followers_count", 0) or 0)

                # post count from DB (always accurate) — scoped to active brand
                li_drafts = await db["content_drafts"].find(
                    {**_brand_scope(user_id, brand_id), "status": "published",
                     "platform": "linkedin",
                     "platform_post_id": {"$exists": True, "$ne": None}},
                    {"_id": 0, "platform_post_id": 1},
                ).to_list(length=50)
                post_count = len(li_drafts)

                # LinkedIn does not allow reading likes/comments for personal posts
                # without Marketing Developer Platform (MDP) access.
                # Return None so the frontend can display "-" instead of misleading "0".
                total_likes = None
                total_comments = None

                return {
                    "account_id": person_urn,
                    "network": "linkedin",
                    "page_name": display_name,
                    "category": None,
                    "followers_count": followers_count,
                    "following_count": None,
                    "posts_count": post_count,
                    "engagement": {
                        "views": None,
                        "likes": total_likes,
                        "comments": total_comments,
                        "shares": None,
                        "reposts": None,
                        "quotes": None,
                    },
                    "engagement_note": "LinkedIn's standard API does not provide engagement stats for personal profiles. Upgrade to LinkedIn Marketing API for full analytics.",
                    "needs_reconnect": False,
                    "platform_specific": {
                        "person_urn": person_urn,
                        "pages": conn.get("pages", []),
                    },
                    "period": {"since": since_ts, "until": until_ts},
                }
            except Exception as e:
                print(f"⚠️ LinkedIn direct account metrics failed for {person_urn}: {e}", flush=True)
                return None

        async def _fetch_facebook_direct_metrics(conn):
            page_id = conn.get("page_id")
            token = conn.get("page_access_token")
            if not page_id or not token:
                return None
            try:
                page_name = conn.get("account_name") or "Facebook Page"
                followers_count = int(conn.get("followers_count", 0) or 0)
                category = conn.get("category")
                total_impressions = total_reach = 0
                total_likes = total_comments = total_shares = 0
                posts_count = 0
                fb_page = {"engagements": 0, "new_follows": 0, "daily_views": [], "daily_reach": []}

                async with _httpx.AsyncClient(timeout=30) as _c:
                    # 1. Page profile — followers, name, category
                    profile_resp = await _c.get(
                        f"{_graph_base}/{page_id}",
                        params={"fields": "name,fan_count,followers_count,category", "access_token": token},
                    )
                    profile = profile_resp.json()
                    if "error" not in profile:
                        page_name = profile.get("name") or page_name
                        followers_count = profile.get("fan_count") or profile.get("followers_count") or followers_count
                        category = profile.get("category") or category
                    else:
                        print(f"⚠️ FB page profile error: {profile.get('error', {}).get('message')}")

                    # 2. Page-level insights — views, reach, engagements, new follows (Meta's
                    # current "media view" metrics; the retired page_impressions is the fallback)
                    from app.agents.social_media_manager.services import direct_analytics as _da
                    fb_page = await _da.facebook_page_insights(_c, _graph_base, page_id, token, since_ts, until_ts)
                    total_impressions = fb_page["views"]
                    total_reach = fb_page["reach"]

                    # 3. Real post engagement — reactions (likes), comments, shares from Graph API
                    try:
                        posts_resp = await _c.get(
                            f"{_graph_base}/{page_id}/posts",
                            params={
                                "fields": "id,created_time,reactions.summary(total_count),comments.summary(total_count),shares",
                                "limit": 100,
                                "since": since_ts,
                                "until": until_ts,
                                "access_token": token,
                            },
                        )
                        posts_data = posts_resp.json().get("data", [])
                        posts_count = len(posts_data)
                        for post in posts_data:
                            reactions = post.get("reactions") or {}
                            total_likes += (reactions.get("summary") or {}).get("total_count", 0)
                            comments = post.get("comments") or {}
                            total_comments += (comments.get("summary") or {}).get("total_count", 0)
                            shares = post.get("shares") or {}
                            total_shares += shares.get("count", 0)
                        print(f"[FB] {posts_count} posts in period → likes={total_likes} comments={total_comments} shares={total_shares}")
                    except Exception as posts_err:
                        print(f"⚠️ FB posts engagement failed: {posts_err}")

                return {
                    "account_id": page_id,
                    "network": "facebook",
                    "page_name": page_name,
                    "category": category,
                    "followers_count": followers_count,
                    "following_count": None,
                    "posts_count": posts_count or None,
                    "engagement": {
                        "views": total_impressions,
                        "likes": total_likes,
                        "comments": total_comments,
                        "shares": total_shares,
                        "reposts": 0,
                        "quotes": 0,
                        "reach": total_reach,
                        "post_engagements": fb_page["engagements"],
                        "new_follows": fb_page["new_follows"],
                    },
                    "engagement_note": f"Facebook Page metrics for the last {days} days (live Graph API)",
                    "platform_specific": {
                        "page_id": page_id,
                        "category": category,
                        "impressions": total_impressions,
                        "reach": total_reach,
                        "daily_views": fb_page["daily_views"],
                        "daily_reach": fb_page["daily_reach"],
                    },
                    "period": {"since": since_ts, "until": until_ts},
                }
            except Exception as e:
                print(f"⚠️ Facebook direct account metrics failed: {e}")
                return None

        async def _fetch_tiktok_direct_metrics(conn):
            """A direct TikTok connection: profile totals (followers, likes, videos) and what
            the account's videos gained in the period, read through TikTok's Display API."""
            from app.agents.social_media_manager.services import tiktok_direct_service as _ttd
            if conn.get("connection_status") != "active" or not conn.get("id"):
                return None
            account_name = conn.get("account_name") or "TikTok"
            base = {
                "account_id": conn["id"],
                "network": "tiktok",
                "page_name": account_name,
                "category": None,
                "followers_count": 0,
                "following_count": None,
                "posts_count": None,
                "engagement": None,
                "period": {"since": since_ts, "until": until_ts},
            }
            try:
                full = await db["social_connections"].find_one({"id": conn["id"]}, {"_id": 0})
                if not full:
                    return None
                if not _ttd.has_analytics_scopes(full):
                    return {**base,
                            "needs_reconnect": True,
                            "engagement_note": "Reconnect TikTok in Connected Accounts to see followers, views, likes, comments and shares.",
                            "platform_specific": {"profile_picture_url": conn.get("profile_picture_url")}}
                token = await _ttd.get_valid_tiktok_access_token(db, full)
                stats_r, videos_r = await _asyncio.gather(
                    _ttd.fetch_user_stats(token), _ttd.list_videos(token, 100), return_exceptions=True
                )
                if isinstance(stats_r, Exception) and isinstance(videos_r, Exception):
                    raise stats_r
                stats = {} if isinstance(stats_r, Exception) else stats_r
                videos = [] if isinstance(videos_r, Exception) else videos_r
                if isinstance(stats_r, Exception):
                    print(f"⚠️ TikTok user stats failed: {stats_r}")
                if isinstance(videos_r, Exception):
                    print(f"⚠️ TikTok video list failed: {videos_r}")

                in_period = [v for v in videos if (v.get("create_time") or 0) >= since_ts]
                def _t(key):
                    return sum(int(v.get(key) or 0) for v in in_period)
                recent = sorted(in_period, key=lambda v: int(v.get("view_count") or 0), reverse=True)[:6]
                return {
                    **base,
                    "page_name": stats.get("display_name") or account_name,
                    "followers_count": int(stats.get("follower_count") or 0),
                    "following_count": stats.get("following_count"),
                    "posts_count": stats.get("video_count"),
                    "engagement": {
                        "views": _t("view_count"),
                        "likes": _t("like_count"),
                        "comments": _t("comment_count"),
                        "shares": _t("share_count"),
                        "reposts": None,
                        "quotes": None,
                        "videos_in_period": len(in_period),
                    },
                    "engagement_note": f"Views, likes, comments and shares on the {len(in_period)} video(s) you posted in the last {days} days (TikTok totals so far).",
                    "platform_specific": {
                        "profile_picture_url": stats.get("avatar_url") or conn.get("profile_picture_url"),
                        "total_likes_received": stats.get("likes_count"),
                        "recent_videos": [
                            {
                                "id": v.get("id"),
                                "title": (v.get("title") or v.get("video_description") or "")[:120],
                                "cover_url": v.get("cover_image_url"),
                                "share_url": v.get("share_url"),
                                "created_at": v.get("create_time"),
                                "duration": v.get("duration"),
                                "views": int(v.get("view_count") or 0),
                                "likes": int(v.get("like_count") or 0),
                                "comments": int(v.get("comment_count") or 0),
                                "shares": int(v.get("share_count") or 0),
                            }
                            for v in recent
                        ],
                    },
                }
            except Exception as e:
                print(f"⚠️ TikTok direct account metrics failed: {e}")
                return None

        async def _fetch_direct_metrics(conn):
            platform = conn.get("platform", "")
            if platform == "tiktok" and conn.get("connected_via") == "tiktok_direct_oauth":
                return await _fetch_tiktok_direct_metrics(conn)
            connected_via = conn.get("connected_via", "")
            if connected_via in ("instagram_direct", "instagram_direct_oauth") or platform == "instagram":
                return await _fetch_instagram_direct_metrics(conn)
            elif platform == "facebook" or connected_via == "facebook_direct_oauth":
                return await _fetch_facebook_direct_metrics(conn)
            return None

        outstand_results, direct_results, linkedin_results = await _asyncio.gather(
            _asyncio.gather(*[_fetch_outstand_metrics(a) for a in outstand_accounts]),
            _asyncio.gather(*[_fetch_direct_metrics(c) for c in direct_conns]),
            _asyncio.gather(*[_fetch_linkedin_direct_metrics(c) for c in linkedin_conns]),
        )

        # A TikTok account connected both ways would show twice: keep the direct one, which
        # carries the richer numbers.
        _has_tiktok_direct = any(r and r.get("network") == "tiktok" for r in direct_results)
        if _has_tiktok_direct:
            outstand_results = [r for r in outstand_results if not (r and r.get("network") == "tiktok")]

        # The same Instagram / Facebook account connected both through Outstand and directly would
        # list twice: keep the direct one (richer numbers), matched on network + name.
        def _acct_names(r):
            ps = r.get("platform_specific") or {}
            return {str(n).strip().lower().lstrip("@") for n in (r.get("page_name"), ps.get("username")) if n}
        _direct_seen = {
            (r["network"], n)
            for r in direct_results if r and r.get("network") in ("instagram", "facebook")
            for n in _acct_names(r)
        }
        outstand_results = [
            r for r in outstand_results
            if not (r and r.get("network") in ("instagram", "facebook")
                    and any((r["network"], n) in _direct_seen for n in _acct_names(r)))
        ]

        account_metrics = [r for r in (*outstand_results, *direct_results, *linkedin_results) if r is not None]

        return UriResponse.get_single_data_response("account_metrics", {
            "has_data": len(account_metrics) > 0,
            "accounts": account_metrics,
        })

    except Exception as e:
        import traceback
        print(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))


# ==============================================================================
# UTILITY ENDPOINTS
# ==============================================================================


@router.get("/platform-requirements/{platform}")
async def get_platform_requirements(platform: str):
    """Get content requirements for a specific platform"""
    try:
        requirements = ContentGenerationService.get_platform_requirements(platform)
        
        if requirements:
            return UriResponse.get_single_data_response("platform_requirements", {
                "platform": platform,
                "requirements": requirements
            })
        else:
            raise HTTPException(status_code=404, detail=f"Platform {platform} not supported")
    
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/draft-image/{draft_id}")
async def get_draft_image(
    draft_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """
    Serve the AI-generated image for a draft as a binary response.
    Used by Outstand to fetch image media when publishing.
    No auth required — URL is unguessable via draft_id.
    """
    from fastapi.responses import Response
    import base64, re

    draft = await db["content_drafts"].find_one({"id": draft_id}, {"image_url": 1})
    if not draft or not draft.get("image_url"):
        raise HTTPException(status_code=404, detail="Image not found")

    data_url = draft["image_url"]
    match = re.match(r"data:([^;]+);base64,(.+)", data_url, re.DOTALL)
    if not match:
        raise HTTPException(status_code=422, detail="Invalid image data")

    mime_type = match.group(1)
    image_bytes = base64.b64decode(match.group(2))
    return Response(content=image_bytes, media_type=mime_type)


@router.get("/drafts/{draft_id}")
async def get_draft(
    draft_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """Get a single draft by ID — scoped to the active brand."""
    user_id = ctx["user_id"]
    scope = _brand_scope(user_id, ctx["brand_id"])

    draft = await db["content_drafts"].find_one({**scope, "id": draft_id}, {"_id": 0})
    if not draft:
        raise HTTPException(status_code=404, detail="Draft not found")

    # Serve base64 images via proxy path (same logic as content-calendar)
    img = draft.get("image_url") or ""
    if img.startswith("data:"):
        draft["image_url"] = f"/social-media/draft-image/{draft_id}"
        draft["has_image"] = True

    return UriResponse.get_single_data_response("draft", draft)


class UpdateDraftRequest(BaseModel):
    text_content: Optional[List[Dict[str, Any]]] = None
    image_url: Optional[str] = None


@router.patch("/drafts/{draft_id}")
async def update_draft(
    draft_id: str,
    body: UpdateDraftRequest,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """Update a draft's text/image content — scoped to the active brand.

    The SDK Gateway's legacy PATCH /api/v1/drafts/{id} only ever scoped by
    the developer's shared account, so under multi-tenant mode every
    end-user could read and overwrite every other end-user's drafts. This
    is the brand-scoped replacement, mirroring GET/DELETE /drafts/{id}
    above.
    """
    user_id = ctx["user_id"]
    scope = _brand_scope(user_id, ctx["brand_id"])

    updates = {k: v for k, v in body.dict(exclude_none=True).items()}
    if not updates:
        raise HTTPException(status_code=400, detail="No fields to update")
    updates["updated_at"] = datetime.utcnow()

    result = await db["content_drafts"].update_one({**scope, "id": draft_id}, {"$set": updates})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Draft not found")

    draft = await db["content_drafts"].find_one({**scope, "id": draft_id}, {"_id": 0})
    return UriResponse.get_single_data_response("draft", draft)


@router.get("/sdk/end-users")
async def list_sdk_end_users(
    limit: int = Query(50, ge=1, le=100),
    skip: int = Query(0, ge=0),
    api_key: APIKey = Depends(verify_api_key),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """List every end-user provisioned under the calling API key, each with
    a summary of their brand setup (name, industry, region, voice, colors,
    onboarding status). This is the SDK client's own admin view — an
    end-user never sees this, only the platform built on top of the SDK
    would (e.g. Feest's own internal team, not an individual restaurant)."""
    from app.services.MultiTenantService import MultiTenantService

    sdk_client = await MultiTenantService.get_or_create_sdk_client(
        api_key_hash=api_key.key_hash,
        api_key_prefix=api_key.key_prefix,
        developer_id=api_key.user_id,
        company_name=api_key.name or "SDK Client",
        db=db,
    )
    if not sdk_client:
        raise HTTPException(status_code=500, detail="Failed to resolve SDK client")

    end_users = await MultiTenantService.get_end_users_for_client(
        sdk_client.sdk_client_id, limit, skip, db
    )

    results = []
    for eu in end_users:
        # brand_profiles docs are looked up (and written) by brand_id, not by
        # a stored end_user_id field — that field exists in the schema but
        # nothing in the real onboarding/save path ever populates it, so
        # querying by it here always returned nothing. brand_profile_id,
        # cached on the end-user doc itself, is the real join key.
        brand = None
        if eu.brand_profile_id:
            brand = await db["brand_profiles"].find_one(
                {"brand_id": eu.brand_profile_id},
                {
                    "_id": 0,
                    "brand_name": 1,
                    "industry": 1,
                    "region": 1,
                    "derived_voice": 1,
                    "brand_colors": 1,
                    "logo_url": 1,
                    "onboarding_completed": 1,
                },
            )
        results.append({
            "end_user_id": eu.end_user_id,
            "external_user_id": eu.external_user_id,
            "external_name": eu.external_name,
            "external_email": eu.external_email,
            "status": eu.status,
            # The brand profile's own onboarding_completed is the accurate
            # signal — the copy on the end-user doc is never updated after
            # creation (mark_end_user_onboarding_complete has no caller).
            "onboarding_completed": bool(brand and brand.get("onboarding_completed")),
            "total_generations": eu.total_generations,
            "total_images": eu.total_images,
            "total_api_calls": eu.total_api_calls,
            "last_active_at": eu.last_active_at,
            "created_at": eu.created_at,
            "setup": brand,
        })

    return UriResponse.get_single_data_response("end_users", {
        "sdk_client_id": sdk_client.sdk_client_id,
        "company_name": sdk_client.company_name,
        "total_end_users": sdk_client.stats.total_end_users if sdk_client.stats else len(results),
        "users": results,
    })


@router.get("/drafts/{draft_id}/image-stream")
async def stream_draft_image(
    draft_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    SSE stream — sends a `image_ready` event with the draft payload the moment
    an image lands on the draft. Times out after 3 minutes.

    Frontend usage:
        const es = new EventSource(`/social-media/drafts/${draftId}/image-stream?token=...`)
        es.addEventListener('image_ready', e => { const draft = JSON.parse(e.data); es.close() })
        es.addEventListener('timeout', () => es.close())
    """
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")

    async def event_stream() -> AsyncGenerator[str, None]:
        poll_interval = 2   # seconds between DB checks
        max_wait = 180      # seconds before giving up
        elapsed = 0

        yield "event: connected\ndata: {}\n\n"

        while elapsed < max_wait:
            await asyncio.sleep(poll_interval)
            elapsed += poll_interval

            draft = await db["content_drafts"].find_one(
                {"id": draft_id, "user_id": user_id},
                {"_id": 0}
            )
            if draft and draft.get("has_image") and draft.get("image_url"):
                img = draft.get("image_url", "")
                if img.startswith("data:"):
                    draft["image_url"] = f"/social-media/draft-image/{draft_id}"
                payload = json.dumps(draft)
                yield f"event: image_ready\ndata: {payload}\n\n"
                return

            yield f"event: waiting\ndata: {elapsed}\n\n"

        yield "event: timeout\ndata: Image generation took too long\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/test")
async def test_endpoint():
    """Simple test endpoint"""
    return {
        "message": "Social Media Manager Agent is working!",
        "status": "success",
        "features": [
            "AI Content Generation",
            "Social Account Connection", 
            "Approval Workflow",
            "Content Scheduling",
            "Image Generation",
            "Analytics Tracking"
        ],
        "timestamp": datetime.utcnow().isoformat()
    }

# ==============================================================================
# AUTO CONTENT GENERATION ENDPOINTS
# ==============================================================================

@router.get("/auto-generate/settings")
async def get_auto_generate_settings(
    ctx: dict = Depends(get_flexible_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """Get (or create) the auto-content generation settings for the active brand.

    Brand-scoped (not just user-scoped) — an agency user manages multiple
    client brands under one login; settings/generation must stay isolated
    per brand the same way Calendar and Brand Profile already are."""
    try:
        doc = await AutoContentService.get_or_create_settings(ctx["user_id"], db, ctx["brand_id"])
        return UriResponse.get_single_data_response("auto_generate_settings", doc)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/auto-generate/settings")
async def update_auto_generate_settings(
    request: AutoGenerateSettingsRequest,
    ctx: dict = Depends(get_flexible_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """Update auto-content generation settings (upsert), scoped to the active brand."""
    try:
        payload = request.dict(exclude_none=True)
        if request.brand_context:
            payload["brand_context"] = request.brand_context.dict(exclude_none=True)
        doc = await AutoContentService.update_settings(ctx["user_id"], payload, db, ctx["brand_id"])
        return UriResponse.get_single_data_response("auto_generate_settings", doc)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/auto-generate/connect-insights")
async def connect_insights(
    request: ConnectInsightsRequest,
    ctx: dict = Depends(get_flexible_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """
    Persist the AiMediaReport generated by account tracking analysis.
    Called automatically by the frontend after the AI media report loads.
    Stores the data in account_analytics_context so the auto-content service
    can use industry, content themes, engagement drivers, and the weekly
    campaign calendar as richer context when generating posts.
    """
    try:
        await AutoContentService.save_analytics_context(
            user_id=ctx["user_id"],
            influencer_id=request.influencer_id,
            platform=request.platform,
            social_user_id=request.social_user_id,
            insights=request.insights,
            db=db,
            brand_id=ctx["brand_id"],
        )
        return UriResponse.get_single_data_response(
            "connect_insights", {"saved": True, "platform": request.platform}
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/auto-generate/trigger")
async def trigger_auto_generate(
    background_tasks: BackgroundTasks,
    ctx: dict = Depends(get_flexible_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """Manually trigger auto-content generation for the active brand."""
    background_tasks.add_task(_run_auto_generate_background, ctx["user_id"], db, ctx["brand_id"])
    return UriResponse.get_single_data_response(
        "auto_generate_trigger",
        {"message": "Auto-content generation started in background", "user_id": ctx["user_id"]},
    )


# ==============================================================================
# BRAND PROFILE ENDPOINTS
# ==============================================================================

@router.get("/brand-profile")
async def get_brand_profile(
    ctx: dict = Depends(get_flexible_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """Get the brand profile (onboarding data) for the active brand."""
    try:
        return await BrandProfileService.get(ctx["user_id"], db, brand_id=ctx["brand_id"])
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/brand-profile/logo")
async def upload_brand_logo(
    file: UploadFile = File(...),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """
    Upload a brand logo image. Saves to local static storage and stores the URL
    in the user's brand profile. Accepted formats: PNG, JPG, WEBP, SVG.
    """
    import os, uuid

    user_id = ctx["user_id"]
    brand_id = ctx.get("brand_id")

    allowed_types = {"image/png", "image/jpeg", "image/jpg", "image/webp", "image/svg+xml"}
    if file.content_type not in allowed_types:
        raise HTTPException(status_code=400, detail=f"Unsupported file type: {file.content_type}. Use PNG, JPG, WEBP, or SVG.")

    try:
        contents = await file.read()
        if len(contents) > 5 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Logo file must be under 5 MB.")

        from app.utils.s3_upload import upload_bytes
        logo_url = await upload_bytes(contents, folder="uri-social/logos")

        # Scope the write to the ACTIVE brand. This previously updated
        # {"user_id": user_id} with no brand_id, so for a multi-brand account
        # update_one wrote the logo onto whichever profile matched first — a
        # DIFFERENT brand than the one being edited (observed live: two brands
        # under one account ended up sharing a single logo).
        from app.models.brand_account import BrandAccount
        personal_bid = BrandAccount.personal_brand_id(user_id)
        if brand_id and brand_id != personal_bid:
            scope = {"brand_id": brand_id}
            set_fields = {"logo_url": logo_url, "brand_id": brand_id,
                          "user_id": user_id, "updated_at": datetime.utcnow()}
        else:
            # personal/solo brand — prefer the brand_id-keyed doc, else the
            # legacy user_id-only doc (from before brand_id existed).
            legacy = await db["brand_profiles"].find_one(
                {"user_id": user_id, "brand_id": {"$exists": False}}, {"_id": 1})
            if legacy:
                scope = {"user_id": user_id, "brand_id": {"$exists": False}}
                set_fields = {"logo_url": logo_url, "updated_at": datetime.utcnow()}
            else:
                scope = {"brand_id": personal_bid}
                set_fields = {"logo_url": logo_url, "brand_id": personal_bid,
                              "user_id": user_id, "updated_at": datetime.utcnow()}

        await db["brand_profiles"].update_one(scope, {"$set": set_fields}, upsert=True)

        return UriResponse.get_single_data_response("logo_upload", {"logo_url": logo_url})

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/brand-profile/sample-template")
async def upload_sample_template(
    file: UploadFile = File(...),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """
    Upload a sample design or content template. Saves to local static storage and
    appends the URL to the user's brand profile sample_template_urls list.
    Accepted formats: PNG, JPG, WEBP, PDF. Max 10 MB per file.
    """
    import os, uuid

    user_id = ctx["user_id"]
    brand_id = ctx.get("brand_id")

    allowed_types = {"image/png", "image/jpeg", "image/jpg", "image/webp", "application/pdf"}
    if file.content_type not in allowed_types:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type: {file.content_type}. Use PNG, JPG, WEBP, or PDF.",
        )

    try:
        contents = await file.read()
        if len(contents) > 10 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="File must be under 10 MB.")

        from app.utils.s3_upload import upload_bytes
        resource_type = "raw" if file.content_type == "application/pdf" else "image"
        file_url = await upload_bytes(contents, folder="uri-social/templates", resource_type=resource_type)

        # Scope the write to the ACTIVE brand — same cross-brand bug as the logo
        # endpoint had: a bare {"user_id": user_id} $push would append the template
        # to whichever brand profile matched first, not the one being edited.
        from app.models.brand_account import BrandAccount
        personal_bid = BrandAccount.personal_brand_id(user_id)
        if brand_id and brand_id != personal_bid:
            scope = {"brand_id": brand_id}
            on_insert = {"brand_id": brand_id, "user_id": user_id}
        else:
            legacy = await db["brand_profiles"].find_one(
                {"user_id": user_id, "brand_id": {"$exists": False}}, {"_id": 1})
            if legacy:
                scope = {"user_id": user_id, "brand_id": {"$exists": False}}
                on_insert = {"user_id": user_id}
            else:
                scope = {"brand_id": personal_bid}
                on_insert = {"brand_id": personal_bid, "user_id": user_id}

        await db["brand_profiles"].update_one(
            scope,
            {
                "$push": {"sample_template_urls": file_url},
                "$set": {"updated_at": datetime.utcnow()},
                "$setOnInsert": on_insert,
            },
            upsert=True,
        )

        return UriResponse.get_single_data_response("sample_template_upload", {"file_url": file_url})

    except HTTPException:
        raise
    except Exception as e:
        print(f"❌ sample-template upload error: {e}\n{traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/brand-profile")
async def save_brand_profile(
    request: BrandProfileRequest,
    ctx: dict = Depends(get_flexible_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """Save or update the brand profile for the active brand."""
    user_id = ctx["user_id"]
    try:
        print(f"🔍 PYDANTIC PARSED REQUEST: logo_position={repr(request.logo_position)}, logo_size={repr(request.logo_size)}, ideal_customer_profile={repr(request.ideal_customer_profile)}, primary_font={repr(request.primary_font)}, secondary_font={repr(request.secondary_font)}")
        # exclude_unset (not exclude_none): BrandProfileService.save() decides whether to
        # touch a field by checking `if field in data`. exclude_none dropped fields sent
        # explicitly as null (e.g. logo_url after "Remove logo"), so the removed logo
        # came back after every save — confirmed live on prod. Prod fix, kept.
        payload = request.dict(exclude_unset=True)
        if isinstance(payload.get("platform_tones"), dict):
            from ..services.brand_profile_service import normalize_platform_tones
            payload["platform_tones"] = normalize_platform_tones(payload["platform_tones"])
        print(f"🔍 PAYLOAD AFTER exclude_none: logo_position={repr(payload.get('logo_position'))}, logo_size={repr(payload.get('logo_size'))}, ideal_customer_profile={repr(payload.get('ideal_customer_profile'))}, primary_font={repr(payload.get('primary_font'))}, secondary_font={repr(payload.get('secondary_font'))}")
        # Serialize nested Pydantic models to plain dicts
        if "guardrails" in payload and hasattr(payload["guardrails"], "dict"):
            payload["guardrails"] = payload["guardrails"].dict(exclude_none=True)
        if "key_dates" in payload:
            payload["key_dates"] = [
                kd.dict() if hasattr(kd, "dict") else kd
                for kd in payload["key_dates"]
            ]
        if "team_members" in payload:
            payload["team_members"] = [
                tm.dict() if hasattr(tm, "dict") else tm
                for tm in payload["team_members"]
            ]
        return await BrandProfileService.save(user_id, payload, db, brand_id=ctx["brand_id"])
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/brand-profile/health")
async def get_playbook_health(
    ctx: dict = Depends(get_active_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """
    How complete the active brand's Playbook is: a weighted score, the most
    valuable things still missing (and which of Jane's jobs each improves),
    and the "used in" map shown under each Playbook field.
    """
    from ..services import playbook_health
    try:
        profile_result = await BrandProfileService.get(ctx["user_id"], db, brand_id=ctx["brand_id"])
        profile = (profile_result.get("responseData") or {}) if profile_result.get("status") else {}
        return UriResponse.get_single_data_response("playbook_health", playbook_health.assess(profile))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _playbook_profile_filter(profile: Dict[str, Any], user_id: str) -> Dict[str, Any]:
    """The exact brand_profiles document a profile came from (older personal
    profiles carry no brand_id)."""
    if profile.get("brand_id"):
        return {"brand_id": profile["brand_id"]}
    return {"user_id": user_id, "brand_id": {"$exists": False}}


@router.get("/brand-profile/suggestions")
async def get_playbook_suggestions(
    ctx: dict = Depends(get_active_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """
    Playbook changes Jane suggests from what the user actually does: how they
    keep editing her drafts, and when their posts perform best. Each one names
    its evidence. Nothing changes until one is applied.
    """
    from ..services import playbook_learning
    try:
        profile_result = await BrandProfileService.get(ctx["user_id"], db, brand_id=ctx["brand_id"])
        profile = (profile_result.get("responseData") or {}) if profile_result.get("status") else {}
        found = await playbook_learning.suggestions_for(db, ctx["user_id"], ctx["brand_id"], profile) if profile else []
        public = [{k: s[k] for k in ("id", "title", "evidence", "change")} for s in found]
        return UriResponse.get_single_data_response("playbook_suggestions", {"suggestions": public})
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class PlaybookSuggestionAction(BaseModel):
    id: str


@router.post("/brand-profile/suggestions/apply")
async def apply_playbook_suggestion(
    request: PlaybookSuggestionAction,
    ctx: dict = Depends(get_active_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """Apply one suggestion. The change is recomputed on the server from the
    current evidence — the client only says which one — so a stale or made-up
    id can't write anything."""
    from ..services import playbook_learning
    profile_result = await BrandProfileService.get(ctx["user_id"], db, brand_id=ctx["brand_id"])
    profile = (profile_result.get("responseData") or {}) if profile_result.get("status") else {}
    if not profile:
        raise HTTPException(status_code=404, detail="Brand Playbook not found")
    found = await playbook_learning.suggestions_for(db, ctx["user_id"], ctx["brand_id"], profile)
    match = next((s for s in found if s["id"] == request.id), None)
    if not match:
        raise HTTPException(status_code=404, detail="That suggestion no longer applies.")
    update = playbook_learning.build_update(match["apply"], profile)
    update["updated_at"] = datetime.utcnow()
    await db["brand_profiles"].update_one(_playbook_profile_filter(profile, ctx["user_id"]), {"$set": update})
    fresh = await BrandProfileService.get(ctx["user_id"], db, brand_id=ctx["brand_id"])
    return UriResponse.get_single_data_response("brand_profile", fresh.get("responseData") or {})


@router.post("/brand-profile/suggestions/dismiss")
async def dismiss_playbook_suggestion(
    request: PlaybookSuggestionAction,
    ctx: dict = Depends(get_active_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """Hide a suggestion for a couple of months."""
    profile_result = await BrandProfileService.get(ctx["user_id"], db, brand_id=ctx["brand_id"])
    profile = (profile_result.get("responseData") or {}) if profile_result.get("status") else {}
    if not profile:
        raise HTTPException(status_code=404, detail="Brand Playbook not found")
    if not re.fullmatch(r"[a-z0-9_'-]{1,120}", request.id):
        raise HTTPException(status_code=400, detail="Invalid suggestion id")
    dismissed = {**(profile.get("playbook_suggestions_dismissed") or {}), request.id: datetime.utcnow()}
    await db["brand_profiles"].update_one(
        _playbook_profile_filter(profile, ctx["user_id"]),
        {"$set": {"playbook_suggestions_dismissed": dismissed}},
    )
    return UriResponse.get_single_data_response("playbook_suggestions", {"dismissed": request.id})


class PlaybookInstructRequest(BaseModel):
    text: str
    source: Optional[str] = "playbook"   # where the owner said it: playbook | create | drafts


class PlaybookUndoRequest(BaseModel):
    change_id: str


async def _active_profile(ctx: dict, db: AsyncIOMotorDatabase) -> Dict[str, Any]:
    profile_result = await BrandProfileService.get(ctx["user_id"], db, brand_id=ctx["brand_id"])
    profile = (profile_result.get("responseData") or {}) if profile_result.get("status") else {}
    if not profile:
        raise HTTPException(status_code=404, detail="Set up your Brand Playbook first.")
    return profile


@router.post("/brand-profile/instruct")
async def instruct_playbook(
    request: PlaybookInstructRequest,
    ctx: dict = Depends(get_active_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """
    "Tell Jane": the owner describes what they want in their own words; Jane
    updates the matching Playbook fields and remembers the rest as standing
    instructions that every writer follows from then on. Returns what changed
    (with a change_id that can be undone) and the updated profile.
    """
    from ..services import playbook_instructions as pi
    profile = await _active_profile(ctx, db)
    source = request.source if request.source in ("playbook", "create", "drafts") else "playbook"
    try:
        result = await pi.instruct(db, ctx["user_id"], ctx["brand_id"], profile, request.text, source=source)
    except pi.InstructError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    fresh = await BrandProfileService.get(ctx["user_id"], db, brand_id=ctx["brand_id"])
    return UriResponse.get_single_data_response("playbook_instruct", {
        **{k: result[k] for k in ("understood", "reply", "changes", "change_id")},
        "added": [pi.public_instruction(i) for i in result["added"]],
        "removed": [pi.public_instruction(i) for i in result["removed"]],
        "profile": fresh.get("responseData") or {},
    })


@router.get("/brand-profile/instructions")
async def list_playbook_instructions(
    ctx: dict = Depends(get_active_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """What Jane is remembering for this brand, and the recent changes made by telling her."""
    from ..services import playbook_instructions as pi
    profile_result = await BrandProfileService.get(ctx["user_id"], db, brand_id=ctx["brand_id"])
    profile = (profile_result.get("responseData") or {}) if profile_result.get("status") else {}
    items = [pi.public_instruction(i) for i in (profile.get("playbook_instructions") or []) if isinstance(i, dict)]
    return UriResponse.get_single_data_response("playbook_instructions", {
        "instructions": items,
        "history": await pi.history(db, ctx["user_id"], ctx["brand_id"]),
    })


@router.delete("/brand-profile/instructions/{instruction_id}")
async def delete_playbook_instruction(
    instruction_id: str,
    ctx: dict = Depends(get_active_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """Stop following one remembered instruction."""
    from ..services import playbook_instructions as pi
    profile = await _active_profile(ctx, db)
    try:
        kept = await pi.remove_instruction(db, ctx["user_id"], profile, instruction_id)
    except pi.InstructError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    return UriResponse.get_single_data_response("playbook_instructions", {
        "instructions": [pi.public_instruction(i) for i in kept],
    })


@router.post("/brand-profile/instruct/undo")
async def undo_playbook_instruct(
    request: PlaybookUndoRequest,
    ctx: dict = Depends(get_active_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """Put back everything one "Tell Jane" update changed (fields edited again since are left alone)."""
    from ..services import playbook_instructions as pi
    profile = await _active_profile(ctx, db)
    try:
        result = await pi.undo(db, ctx["user_id"], ctx["brand_id"], profile, request.change_id)
    except pi.InstructError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    fresh = await BrandProfileService.get(ctx["user_id"], db, brand_id=ctx["brand_id"])
    return UriResponse.get_single_data_response("playbook_instruct_undo", {
        **result, "profile": fresh.get("responseData") or {},
    })


PLAYBOOK_PREVIEWS_PER_DAY = 20          # previews actually written
PLAYBOOK_PREVIEW_ATTEMPTS_PER_DAY = 60  # every request, as a guard against hammering the model


class PlaybookPreviewRequest(BaseModel):
    platform: Optional[str] = "instagram"


@router.post("/brand-profile/preview-voice")
async def preview_playbook_voice(
    request: PlaybookPreviewRequest,
    ctx: dict = Depends(get_active_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """
    "Preview Jane's voice": one sample caption written from the Playbook as
    it is saved right now, through the same brand instructions real posts
    get. Nothing is saved as a draft and no credits are used; capped per day.
    """
    from app.services.AIService import AIService
    from ..services import brand_brief
    from ..services.content_generation_service import ContentGenerationService

    user_id = ctx["user_id"]
    day_key = f"{user_id}:{datetime.utcnow().strftime('%Y-%m-%d')}"
    # Only previews that were actually written count toward the daily limit
    # ("written"). Every click used to count, including ones that failed or
    # were refused, so the limit ran out without the user seeing 20 previews.
    usage = await db["playbook_preview_usage"].find_one_and_update(
        {"_id": day_key}, {"$inc": {"count": 1}, "$setOnInsert": {"created_at": datetime.utcnow()}},
        upsert=True, return_document=True,
    )
    if (usage or {}).get("written", 0) >= PLAYBOOK_PREVIEWS_PER_DAY \
            or (usage or {}).get("count", 1) > PLAYBOOK_PREVIEW_ATTEMPTS_PER_DAY:
        raise HTTPException(
            status_code=429,
            detail=f"You've used today's {PLAYBOOK_PREVIEWS_PER_DAY} voice previews — more tomorrow. "
                   f"Your Playbook still applies to everything Jane writes.",
        )

    profile_result = await BrandProfileService.get(user_id, db, brand_id=ctx["brand_id"])
    profile = (profile_result.get("responseData") or {}) if profile_result.get("status") else {}
    if not profile:
        raise HTTPException(status_code=400, detail="Fill in your Brand Playbook first.")
    bc = BrandProfileService.to_brand_context(profile)
    platform = (request.platform or "instagram").lower()
    if platform not in ContentGenerationService.PLATFORM_PROMPTS:
        platform = "instagram"
    # The very function real posts are written by — same prompt, same banned-word
    # check and one auto-fix — so the preview can't look better or worse than a
    # real post. It writes nothing to the database.
    result = await ContentGenerationService._generate_platform_content(
        platform, "Introduce what this business offers and invite people to take the next step.",
        request_id="playbook_preview", user_id=user_id, brand_context=bc,
    )
    if not result.get("status"):
        raise HTTPException(status_code=503, detail="Jane is busy right now — try again in a minute.")
    await db["playbook_preview_usage"].update_one({"_id": day_key}, {"$inc": {"written": 1}})
    generated = result.get("responseData") or {}
    hashtags = [str(h).lstrip("#") for h in (generated.get("hashtags") or [])]
    caption = (generated.get("content") or "").strip()
    if hashtags:
        caption = f"{caption}\n\n{' '.join('#' + h for h in hashtags)}"
    return UriResponse.get_single_data_response("playbook_preview", {
        "caption": caption,
        "platform": platform,
        "banned_words_used": brand_brief.violations(caption, bc),
        "playbook_issues": (generated.get("ai_metadata") or {}).get("playbook_issues") or [],
    })


@router.get("/brand-profile/next-posting-time")
async def get_next_posting_time(
    platform: str = "",
    ctx: dict = Depends(get_active_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """
    The brand's next preferred posting time for `platform`, from the Brand
    Playbook's posting-time preferences in the brand's local timezone. The
    schedule picker uses it as its default time.
    """
    from ..services import posting_preferences
    try:
        profile_result = await BrandProfileService.get(ctx["user_id"], db, brand_id=ctx["brand_id"])
        profile = (profile_result.get("responseData") or {}) if profile_result.get("status") else {}
        when = posting_preferences.next_post_time(profile, platform)
        return UriResponse.get_single_data_response("next_posting_time", {
            "scheduled_datetime": when.isoformat() + "Z",
            "timezone": str(posting_preferences.brand_timezone(profile)),
            "mode": (profile or {}).get("posting_time_mode") or "ai",
        })
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/brand-profile/business-pulse")
async def get_business_pulse(
    ctx: dict = Depends(get_flexible_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """
    Get just the Business Pulse fields (current promotions/campaigns/news/
    milestones/new products) + freshness for the active brand — a separate,
    higher-frequency surface from the main brand profile, see save_business_pulse.
    """
    try:
        profile_result = await BrandProfileService.get(ctx["user_id"], db, brand_id=ctx["brand_id"])
        profile = (profile_result.get("responseData") or {}) if profile_result.get("status") else {}
        updated_at = (profile or {}).get("business_pulse_updated_at")
        return UriResponse.get_single_data_response("business_pulse", {
            **((profile or {}).get("business_pulse") or {}),
            "updated_at": updated_at.isoformat() if updated_at else None,
        })
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/brand-profile/business-pulse")
async def save_business_pulse(
    request: BusinessPulseRequest,
    ctx: dict = Depends(get_flexible_brand_context),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """
    Save the Business Pulse panel. Only ever touches business_pulse.* — never
    the other ~50 brand profile fields, since this is a separate, more
    frequently-hit surface than the main onboarding wizard/Playbook save.
    """
    try:
        payload = {"business_pulse": request.dict(exclude_none=True)}
        return await BrandProfileService.save(ctx["user_id"], payload, db, brand_id=ctx["brand_id"])
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/brand-profile/analyze-voice-samples")
async def analyze_voice_samples(
    request: Dict[str, Any],
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    Analyze sample captions to extract voice patterns.

    Caption Voice System (PRD Section 6) - Voice Sample Analysis

    Request body:
    {
        "sample_captions": ["caption 1", "caption 2", "caption 3"],
        "merge_with_profile": true  // optional, default true
    }

    Returns the analysis and optionally updates the user's brand profile
    with merged voice settings.
    """
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")

    try:
        sample_captions = request.get("sample_captions", [])
        merge_with_profile = request.get("merge_with_profile", True)

        if not sample_captions or len(sample_captions) == 0:
            raise HTTPException(status_code=400, detail="sample_captions is required and must not be empty")

        if len(sample_captions) > 5:
            raise HTTPException(status_code=400, detail="Maximum 5 sample captions allowed")

        # Analyze the samples
        analysis = await VoiceSampleAnalyzerService.analyze_voice_samples(sample_captions)

        # If merge_with_profile is true, update the brand profile
        if merge_with_profile:
            # Get current profile
            profile_result = await BrandProfileService.get(user_id, db)
            if profile_result.get("status"):
                profile_data = profile_result.get("responseData") or {}
                current_voice_profile = profile_data.get("voice_profile") or {}

                # Merge analysis with current profile
                updated_voice_profile = VoiceSampleAnalyzerService.merge_analysis_with_profile(
                    current_voice_profile,
                    analysis
                )

                # Save updated profile
                await BrandProfileService.save(
                    user_id,
                    {
                        "voice_profile": updated_voice_profile,
                        "voice_sample_analysis": analysis,
                    },
                    db
                )

                return UriResponse.get_single_data_response("voice_analysis", {
                    "analysis": analysis,
                    "updated_voice_profile": updated_voice_profile,
                    "merged": True,
                })

        # Return analysis only
        return UriResponse.get_single_data_response("voice_analysis", {
            "analysis": analysis,
            "merged": False,
        })

    except HTTPException:
        raise
    except Exception as e:
        print(f"Error analyzing voice samples: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to analyze voice samples: {str(e)}")


# ==============================================================================
# BACKGROUND TASKS
# ==============================================================================

def _pick_rotating_cta(cta_styles_list: Optional[List[str]], rotation_index: int,
                       default_link: Optional[str] = None) -> tuple:
    """The ONE way a CTA is chosen from a brand's cta_styles list — shared by
    every content-generation path that needs one.

    Confirmed live (Oct 2026): five call sites each independently
    reimplemented this. Four agreed on deterministic round-robin via
    cta_rotation_index; the fifth (upload_user_content's inline "same logic
    as normal generation" copy, which drifted from what it was commented to
    match) used random.choice instead, so the same brand got a different CTA
    rotation behaviour depending on which upload path generated the post.
    One function now, so the five can never drift again.

    Returns (chosen_cta_text, next_rotation_index_to_persist) — the caller
    only needs to persist next_rotation_index when it actually came from
    cta_styles (an unchanged rotation_index is returned back when falling
    through to default_link, so a caller that always writes it back is
    still safe — it just re-saves the same value).

    default_link falls through to the literal "Link in bio" when unset, with
    the URL scheme stripped either way for a cleaner on-image/on-post
    display (the one piece of this logic that used to exist in ONLY the
    upload_user_content copy — now applied everywhere, not just there).
    """
    if isinstance(cta_styles_list, list) and cta_styles_list:
        idx = rotation_index if 0 <= rotation_index < len(cta_styles_list) else 0
        return cta_styles_list[idx], (idx + 1) % len(cta_styles_list)
    link = default_link or "Link in bio"
    if isinstance(link, str):
        link = link.replace("https://", "").replace("http://", "")
    return link, rotation_index


def _resolve_platform_style_pool(bp: Dict[str, Any], platform: str) -> tuple:
    """
    Per-platform visual style override resolution. If `platform` has its own
    style/guide pool in bp's *_by_platform maps, returns a new dict with
    style_selections/style_prompt_fragments/selected_custom_guides/
    selected_custom_guides_v2/style_rotation_index substituted for that
    platform's values, under the SAME keys _generate_image_bg's two
    selection branches already read via bp.get(...) — so those branches need
    zero further changes to become platform-aware, whether called for the
    brand default or an override. Falls back to bp's own (brand-wide) values
    completely untouched when no override exists for this platform — a
    brand that never sets one up behaves identically to before this existed.

    No per-platform prompt-fragment freezing (yet) — style_prompt_fragments
    comes back empty for an override, which is an already-supported path
    (falls back to a live get_prompt_fragment(slug) lookup). Accepted
    simplification: unlike the brand default's frozen-at-selection-time
    fragments, a future library edit to a slug's own fragment would reach an
    override immediately.

    Returns (resolved_bp, rotation_field_path) — the second value is which
    Mongo field a rotation-index write-back should target: the flat
    style_rotation_index, or that platform's own entry in
    style_rotation_index_by_platform.
    """
    platform_styles = (bp.get("style_selections_by_platform") or {}).get(platform) or []
    platform_guides_v1 = (bp.get("selected_custom_guides_by_platform") or {}).get(platform) or []
    platform_guides_v2 = (bp.get("selected_custom_guides_v2_by_platform") or {}).get(platform) or []
    if platform_styles or platform_guides_v1 or platform_guides_v2:
        resolved = {
            **bp,
            "style_selections": platform_styles,
            "style_prompt_fragments": [],
            "selected_custom_guides": platform_guides_v1,
            "selected_custom_guides_v2": platform_guides_v2,
            "style_rotation_index": int((bp.get("style_rotation_index_by_platform") or {}).get(platform) or 0),
        }
        return resolved, f"style_rotation_index_by_platform.{platform}"
    return bp, "style_rotation_index"


async def _resolve_carousel_shared_context(
    db: AsyncIOMotorDatabase,
    brand_context: Dict[str, Any],
    style_override: Optional[List[str]],
    carousel_id: str,
    platform: str,
) -> Dict[str, Any]:
    """
    Resolve the carousel-wide custom visual guide and CTA exactly once, before
    any per-slide image-generation task is created, and return a NEW dict for
    this carousel's slides to share.

    The custom guide, the CTA, AND (as of Oct 2026) the library style choice
    are all genuinely shared state for the whole carousel. Previously this was
    resolved lazily inside _generate_image_bg itself — slide 0's task would
    resolve+write it, every other slide's task would read it back — but all
    slides' tasks are fired concurrently with no ordering guarantee, so slides
    that read before slide 0 finished writing silently got no style/CTA at
    all. Resolving here, before the per-slide tasks are even created, removes
    the race entirely while leaving per-slide image generation exactly as
    parallel as before.

    Confirmed live (Oct 2026): a brand with NO custom guide configured (just
    several library style_selections) got a visibly different style on every
    slide of the SAME carousel — slide 0 got style_selections[0], slide 1 got
    style_selections[1], etc., via `slide_index % len(style_selections)` in
    _generate_image_bg's fallback branch. That rotation is correct and
    intentional ACROSS different posts over time (so a brand's whole feed
    doesn't look identical) — it was just also, incorrectly, being applied
    WITHIN one carousel, where every slide must obviously share one style.
    Resolved here instead: pick_next_style is called exactly once per
    carousel, the same way the custom-guide branch above already locks one
    guide for the whole carousel, and style_rotation_index still advances
    normally from one carousel/post to the next.

    Returns a new dict (never mutates `brand_context` in place) since the same
    brand_context object is reused across other drafts/carousels in the same
    request. `platform` is needed for _resolve_platform_style_pool — a
    carousel's slides all share one platform, so this is resolved once per
    carousel just like the guide/CTA choice themselves.
    """
    _bc_brand_id = brand_context.get("brand_id", "")
    _bc_user_id = brand_context.get("user_id", "")
    _style_profile_scope = {"brand_id": _bc_brand_id} if _bc_brand_id else {"user_id": _bc_user_id}

    resolved = dict(brand_context)

    _bp = await db["brand_profiles"].find_one(
        _style_profile_scope,
        {
            "style_selections": 1, "style_prompt_fragments": 1, "style_rotation_index": 1, "industry": 1,
            "selected_custom_guides": 1, "selected_custom_guides_v2": 1,
            "style_selections_by_platform": 1, "selected_custom_guides_by_platform": 1,
            "selected_custom_guides_v2_by_platform": 1, "style_rotation_index_by_platform": 1,
            "cta_rotation_index": 1,
        },
    ) or {}
    _bp, _rotation_field_path = _resolve_platform_style_pool(_bp, platform)

    _custom_guide_ids_v1 = _bp.get("selected_custom_guides") or []
    _custom_guide_ids_v2 = _bp.get("selected_custom_guides_v2") or []
    _all_custom_guide_ids = [] if style_override else (_custom_guide_ids_v1 + _custom_guide_ids_v2)

    if _all_custom_guide_ids:
        from app.agents.social_media_manager.services.custom_visual_guide_service import CustomVisualGuideService

        _rotation_index = int(_bp.get("style_rotation_index") or 0)
        _custom_guide_id = _all_custom_guide_ids[_rotation_index % len(_all_custom_guide_ids)]
        is_v2 = _custom_guide_id in _custom_guide_ids_v2

        if is_v2:
            custom_guide = await db["custom_visual_guides"].find_one({"_id": ObjectId(_custom_guide_id), "version": "v2"})
            if custom_guide:
                _slug = f"custom_v2_{_custom_guide_id[:8]}"
                _next_index = (_rotation_index + 1) % (len(_all_custom_guide_ids) + len(_bp.get("style_selections") or []))
                _v2_ref = custom_guide.get("original_image_url")
                resolved.update({
                    "style_slug": _slug,
                    "custom_guide_v2_id": _custom_guide_id,
                    "custom_guide_v2_reference_image": _v2_ref,
                })
                await db["content_drafts"].update_one(
                    {"id": carousel_id},
                    {"$set": {"carousel_style_slug": _slug, "carousel_custom_guide_v2_id": _custom_guide_id, "carousel_custom_guide_v2_ref": _v2_ref}},
                )
                await db["brand_profiles"].update_one(_style_profile_scope, {"$set": {_rotation_field_path: _next_index}})
                print(f"🎨 Custom V2 guide [{custom_guide.get('name')}] resolved once for carousel {carousel_id}")
        else:
            custom_guide = await CustomVisualGuideService.get_guide_detail(_custom_guide_id, db)
            if custom_guide:
                _fragment = custom_guide.get("prompt_fragment", "")
                _slug = f"custom_{_custom_guide_id[:8]}"
                _next_index = (_rotation_index + 1) % (len(_all_custom_guide_ids) + len(_bp.get("style_selections") or []))
                resolved.update({"style_prompt_fragment": _fragment, "style_slug": _slug, "custom_guide_id": _custom_guide_id})
                await db["content_drafts"].update_one(
                    {"id": carousel_id},
                    {"$set": {"carousel_style_slug": _slug, "carousel_style_fragment": _fragment}},
                )
                await db["brand_profiles"].update_one(_style_profile_scope, {"$set": {_rotation_field_path: _next_index}})
                await CustomVisualGuideService.track_guide_usage(_custom_guide_id, False, db)
                print(f"🎨 Custom V1 guide [{custom_guide.get('name')}] resolved once for carousel {carousel_id}")
    else:
        # No custom guide: pick ONE library style for the whole carousel —
        # not per slide. style_rotation_index still advances normally so the
        # NEXT carousel/post gets a different style, same as a regular post.
        from app.agents.social_media_manager.services.style_library import pick_next_style, get_prompt_fragment

        _style_selections = style_override or (_bp.get("style_selections") or [])
        _style_prompt_fragments = [] if style_override else (_bp.get("style_prompt_fragments") or [])
        _rotation_index = int(_bp.get("style_rotation_index") or 0)
        _industry = _bp.get("industry") or brand_context.get("industry", "")

        _slug, _fragment, _next_index = pick_next_style(
            _style_selections, _rotation_index, _industry, _style_prompt_fragments
        )
        if _fragment:
            resolved.update({"style_prompt_fragment": _fragment, "style_slug": _slug})
            await db["content_drafts"].update_one(
                {"id": carousel_id},
                {"$set": {"carousel_style_slug": _slug, "carousel_style_fragment": _fragment}},
            )
            # Matches the regular (non-carousel) post branch's own
            # unconditional write-back below, for the identical reason.
            await db["brand_profiles"].update_one(_style_profile_scope, {"$set": {_rotation_field_path: _next_index}})
            print(f"🎨 Style [{_slug}] resolved once for carousel {carousel_id}")

    _carousel_cta = brand_context.get("override_cta")
    if not _carousel_cta:
        _cta_rotation_index = int(brand_context.get("cta_rotation_index", 0) or 0)
        _carousel_cta, _cta_next_index = _pick_rotating_cta(
            brand_context.get("cta_styles"), _cta_rotation_index, brand_context.get("default_link")
        )
        if _cta_next_index != _cta_rotation_index:
            await db["brand_profiles"].update_one(
                _style_profile_scope,
                {"$set": {"cta_rotation_index": _cta_next_index}},
            )
    await db["content_drafts"].update_one(
        {"id": carousel_id}, {"$set": {"carousel_cta_text": _carousel_cta}}
    )
    resolved["override_cta"] = _carousel_cta
    print(f"🎯 CTA [{_carousel_cta}] resolved once for carousel {carousel_id}")

    # Tells _generate_image_bg's carousel branch that custom-guide + CTA are
    # already resolved for every slide — skip its own resolve-or-reuse logic.
    resolved["_carousel_context_resolved"] = True

    return resolved


async def _generate_image_bg(
    draft_id: str,
    platform: str,
    content: str,
    seed_content: str,
    brand_context: Dict[str, Any],
    db: AsyncIOMotorDatabase,
    reference_image: Optional[str] = None,
    reference_images: Optional[List[str]] = None,
    reference_image_meta: Optional[List[Dict[str, Any]]] = None,
    post_type: str = "feed",
    slide_index: Optional[int] = None,
    image_model: Optional[str] = None,
    total_slides: Optional[int] = None,
    carousel_id: Optional[str] = None,
    style_override: Optional[List[str]] = None,
    use_true_compositing: bool = False,
):
    """
    Background task: generate an image for an existing draft and save it to DB.
    Runs after the text-only response has already been returned to the frontend.

    use_true_compositing: opt-in only, default False — every existing caller keeps
    today's behaviour unchanged. When True (and a reference_image is present),
    routes to ImageContentService._generate_platform_image_composited instead of
    the standard AI-redraw path — see that method's docstring for why. (Not
    combinable with reference_images having more than one entry — true
    compositing is single-product only; see its own docstring.)
    reference_images/reference_image_meta: see ImageContentService.
    _generate_platform_image's docstring — more than one entry switches to the
    multi-reference combine path there.
    For carousel posts, slide_index indicates which slide this image belongs to,
    and carousel_id ensures all slides share the same visual style.
    For story posts, uses the story (9:16) image spec.
    """
    import re
    import os
    import base64

    print(
        f"🖼️📥 [REF-IMG TRACE] _generate_image_bg entry: draft={draft_id[:12]} post_type={post_type} "
        f"slide_index={slide_index} reference_image={'<set, len=' + str(len(reference_image)) + '>' if reference_image else None}"
    )

    try:
        from app.agents.social_media_manager.services.style_library import pick_next_style, get_prompt_fragment

        # Build the correct brand profile scope for style lookups.
        # Using user_id alone returns the personal brand profile even when an agency
        # brand is active — use brand_id when available so the right style/font is used.
        _bc_brand_id = brand_context.get("brand_id", "")
        _bc_user_id = brand_context.get("user_id", "")
        _style_profile_scope = {"brand_id": _bc_brand_id} if _bc_brand_id else {"user_id": _bc_user_id}

        if post_type == "carousel" and carousel_id and slide_index is not None:
            # ── Visual style: cycles PER SLIDE, not locked for the whole carousel ──
            # slide 0 gets style_override[0] (or style_selections[0]), slide 1 gets
            # [1], etc, wrapping if there are more slides than styles. Each slide
            # computes its own index independently from the (explicit override or
            # brand-profile) style list and its own slide_index — no cross-slide
            # cache to race on, since these run concurrently as separate asyncio
            # tasks. Custom visual guides are a different feature and still lock
            # one guide for the whole carousel (unchanged) — mixing guides
            # mid-carousel isn't what a "custom guide" selection is for, and an
            # explicit style_override always means the user picked library styles
            # for this generation, so it takes priority over any custom guide.
            # The caller (complete_social_manager's generate_content) now resolves
            # the custom guide + CTA exactly once per carousel, before any slide's
            # task is created, via _resolve_carousel_shared_context — brand_context
            # already carries the resolved fields in that case, flagged by
            # _carousel_context_resolved. Fall back to resolving it here (the
            # original slide-0-writes/others-read behaviour) only when some other
            # caller invokes this function directly without pre-resolving.
            _carousel_context_already_resolved = bool(brand_context.get("_carousel_context_resolved"))

            _bp = await db["brand_profiles"].find_one(
                _style_profile_scope,
                {
                    "style_selections": 1, "style_prompt_fragments": 1, "style_rotation_index": 1, "industry": 1,
                    "selected_custom_guides": 1, "selected_custom_guides_v2": 1,
                    "style_selections_by_platform": 1, "selected_custom_guides_by_platform": 1,
                    "selected_custom_guides_v2_by_platform": 1, "style_rotation_index_by_platform": 1,
                },
            ) or {}

            # Per-platform override resolution — see _resolve_platform_style_pool.
            _bp, _rotation_field_path = _resolve_platform_style_pool(_bp, platform)
            if _rotation_field_path != "style_rotation_index":
                print(f"🎨 [{platform}] has its own style/guide override — using it instead of the brand default")

            _custom_guide_ids_v1 = _bp.get("selected_custom_guides") or []
            _custom_guide_ids_v2 = _bp.get("selected_custom_guides_v2") or []
            _all_custom_guide_ids = [] if style_override else (_custom_guide_ids_v1 + _custom_guide_ids_v2)
            _custom_guide_id = None  # Initialize to avoid UnboundLocalError

            if _all_custom_guide_ids and _carousel_context_already_resolved:
                print(f"🎨 Custom guide already resolved by caller for carousel {carousel_id}, slide {slide_index + 1}/{total_slides}")
            elif _all_custom_guide_ids:
                # Custom guide: still locked to first slide, reused for the rest.
                if slide_index == 0:
                    from app.agents.social_media_manager.services.custom_visual_guide_service import CustomVisualGuideService
                    from app.agents.social_media_manager.services.custom_visual_guide_v2_service import CustomVisualGuideV2Service

                    _rotation_index = int(_bp.get("style_rotation_index") or 0)
                    _custom_guide_id = _all_custom_guide_ids[_rotation_index % len(_all_custom_guide_ids)]
                    is_v2 = _custom_guide_id in _custom_guide_ids_v2

                    if is_v2:
                        custom_guide = await db["custom_visual_guides"].find_one({"_id": ObjectId(_custom_guide_id), "version": "v2"})
                        if custom_guide:
                            _slug = f"custom_v2_{_custom_guide_id[:8]}"
                            _next_index = (_rotation_index + 1) % (len(_all_custom_guide_ids) + len(_bp.get("style_selections") or []))
                            _v2_ref = custom_guide.get("original_image_url")
                            brand_context = {
                                **brand_context,
                                "style_slug": _slug,
                                "custom_guide_v2_id": _custom_guide_id,
                                "custom_guide_v2_reference_image": _v2_ref,
                            }
                            await db["content_drafts"].update_one(
                                {"id": carousel_id},
                                {"$set": {"carousel_style_slug": _slug, "carousel_custom_guide_v2_id": _custom_guide_id, "carousel_custom_guide_v2_ref": _v2_ref}},
                            )
                            await db["brand_profiles"].update_one(_style_profile_scope, {"$set": {_rotation_field_path: _next_index}})
                            print(f"🎨 Custom V2 guide [{custom_guide.get('name')}] applied for all {total_slides} carousel slides")
                    else:
                        custom_guide = await CustomVisualGuideService.get_guide_detail(_custom_guide_id, db)
                        if custom_guide:
                            _fragment = custom_guide.get("prompt_fragment", "")
                            _slug = f"custom_{_custom_guide_id[:8]}"
                            _next_index = (_rotation_index + 1) % (len(_all_custom_guide_ids) + len(_bp.get("style_selections") or []))
                            brand_context = {**brand_context, "style_prompt_fragment": _fragment, "style_slug": _slug, "custom_guide_id": _custom_guide_id}
                            await db["content_drafts"].update_one(
                                {"id": carousel_id},
                                {"$set": {"carousel_style_slug": _slug, "carousel_style_fragment": _fragment}},
                            )
                            await db["brand_profiles"].update_one(_style_profile_scope, {"$set": {_rotation_field_path: _next_index}})
                            await CustomVisualGuideService.track_guide_usage(_custom_guide_id, False, db)
                            print(f"🎨 Custom V1 guide [{custom_guide.get('name')}] applied for all {total_slides} carousel slides")
                else:
                    draft = await db["content_drafts"].find_one(
                        {"id": carousel_id},
                        {"carousel_style_slug": 1, "carousel_style_fragment": 1, "carousel_custom_guide_v2_id": 1, "carousel_custom_guide_v2_ref": 1},
                    )
                    if draft:
                        _slug = draft.get("carousel_style_slug")
                        if draft.get("carousel_custom_guide_v2_id"):
                            brand_context = {
                                **brand_context,
                                "style_slug": _slug,
                                "custom_guide_v2_id": draft["carousel_custom_guide_v2_id"],
                                "custom_guide_v2_reference_image": draft.get("carousel_custom_guide_v2_ref"),
                            }
                        elif draft.get("carousel_style_fragment"):
                            brand_context = {**brand_context, "style_prompt_fragment": draft["carousel_style_fragment"], "style_slug": _slug}
                        print(f"🎨 Reusing carousel custom guide [{_slug}] for slide {slide_index + 1}/{total_slides}")
            elif _carousel_context_already_resolved:
                # No custom guide, but the caller already resolved ONE
                # library style for the whole carousel — brand_context
                # already carries style_slug/style_prompt_fragment. Do
                # nothing here; in particular, do NOT fall through to the
                # per-slide-index rotation below, which is exactly the bug
                # this whole pre-resolution step exists to prevent (PRD
                # confirmed live, Oct 2026: a 3-slide carousel came back
                # with 3 visibly different styles — slide_index % len(...)
                # picking a different library style per slide).
                print(f"🎨 Style already resolved by caller for carousel {carousel_id}, slide {slide_index + 1}/{total_slides}")
            else:
                # Library styles (or an on-the-fly override): rotate per slide.
                # Fallback only — reached when some other caller invokes this
                # function directly without pre-resolving via
                # _resolve_carousel_shared_context.
                _style_selections = style_override or (_bp.get("style_selections") or [])
                _style_prompt_fragments = [] if style_override else (_bp.get("style_prompt_fragments") or [])
                _industry = _bp.get("industry") or brand_context.get("industry", "")

                if _style_selections:
                    _idx = slide_index % len(_style_selections)
                    _slug = _style_selections[_idx]
                    if _style_prompt_fragments and _idx < len(_style_prompt_fragments) and _style_prompt_fragments[_idx]:
                        _fragment = _style_prompt_fragments[_idx]
                    else:
                        _fragment = get_prompt_fragment(_slug)
                else:
                    _slug, _fragment, _ = pick_next_style([], 0, _industry, [])

                if _fragment:
                    brand_context = {**brand_context, "style_prompt_fragment": _fragment, "style_slug": _slug}
                    _pos = f"{(_idx + 1) if _style_selections else 1}/{len(_style_selections) or 1}"
                    print(f"🎨 Slide {slide_index + 1}/{total_slides} style [{_slug}] ({_pos} in rotation)")

            # ── CTA: still locked once for the whole carousel ──
            # _generate_platform_image() picks (and round-robin rotates) its own CTA
            # every time it's called, and it's called once PER SLIDE, concurrently,
            # all sharing the same brand_context dict — so without locking it here,
            # each slide could race onto a different cta_rotation_index and end up
            # with a different CTA than its neighbours in the same carousel.
            if _carousel_context_already_resolved:
                print(f"🎯 CTA already resolved by caller for carousel {carousel_id}, slide {slide_index + 1}/{total_slides}")
            elif slide_index == 0:
                _carousel_cta = brand_context.get("override_cta")
                if not _carousel_cta:
                    _cta_rotation_index = int(brand_context.get("cta_rotation_index", 0) or 0)
                    _carousel_cta, _cta_next_index = _pick_rotating_cta(
                        brand_context.get("cta_styles"), _cta_rotation_index, brand_context.get("default_link")
                    )
                    if _cta_next_index != _cta_rotation_index:
                        await db["brand_profiles"].update_one(
                            _style_profile_scope,
                            {"$set": {"cta_rotation_index": _cta_next_index}},
                        )
                await db["content_drafts"].update_one(
                    {"id": carousel_id}, {"$set": {"carousel_cta_text": _carousel_cta}}
                )
                brand_context = {**brand_context, "override_cta": _carousel_cta}
                print(f"🎯 CTA [{_carousel_cta}] locked for all {total_slides} carousel slides")
            else:
                draft = await db["content_drafts"].find_one({"id": carousel_id}, {"carousel_cta_text": 1})
                _carousel_cta = draft.get("carousel_cta_text") if draft else None
                if _carousel_cta:
                    brand_context = {**brand_context, "override_cta": _carousel_cta}
                    print(f"🎯 Reusing carousel CTA [{_carousel_cta}] for slide {slide_index + 1}/{total_slides}")
        else:
            # Regular post: check for custom guides (V1 + V2) first, then fallback to style rotation
            _bp = await db["brand_profiles"].find_one(
                _style_profile_scope,
                {
                    "style_selections": 1, "style_prompt_fragments": 1, "style_rotation_index": 1, "industry": 1,
                    "selected_custom_guides": 1, "selected_custom_guides_v2": 1,
                    "style_selections_by_platform": 1, "selected_custom_guides_by_platform": 1,
                    "selected_custom_guides_v2_by_platform": 1, "style_rotation_index_by_platform": 1,
                },
            ) or {}

            # Per-platform override resolution — see _resolve_platform_style_pool.
            _bp, _rotation_field_path = _resolve_platform_style_pool(_bp, platform)
            if _rotation_field_path != "style_rotation_index":
                print(f"🎨 [{platform}] has its own style/guide override — using it instead of the brand default")

            # An on-the-fly style override always takes priority over custom guides too.
            _custom_guide_ids_v1 = _bp.get("selected_custom_guides") or []
            _custom_guide_ids_v2 = _bp.get("selected_custom_guides_v2") or []
            _all_custom_guide_ids = [] if style_override else (_custom_guide_ids_v1 + _custom_guide_ids_v2)
            _custom_guide_id = None  # Initialize to avoid UnboundLocalError

            if style_override:
                _slug = style_override[0]
                _fragment = get_prompt_fragment(_slug)
                if _fragment:
                    brand_context = {**brand_context, "style_prompt_fragment": _fragment, "style_slug": _slug}
                    print(f"🎨 Style override [{_slug}] applied for this image")
            elif _all_custom_guide_ids:
                # Rotate through custom guides (V1 + V2) like library styles
                from app.agents.social_media_manager.services.custom_visual_guide_service import CustomVisualGuideService
                from app.agents.social_media_manager.services.custom_visual_guide_v2_service import CustomVisualGuideV2Service

                _rotation_index = int(_bp.get("style_rotation_index") or 0)
                _custom_guide_id = _all_custom_guide_ids[_rotation_index % len(_all_custom_guide_ids)]

                # Determine if this is V1 or V2
                is_v2 = _custom_guide_id in _custom_guide_ids_v2

                if is_v2:
                    # V2: Load guide and apply reference image
                    custom_guide = await db["custom_visual_guides"].find_one({"_id": ObjectId(_custom_guide_id), "version": "v2"})
                    if custom_guide:
                        _fragment = ""  # V2 doesn't use prompt fragments
                        _slug = f"custom_v2_{_custom_guide_id[:8]}"
                        _next_index = (_rotation_index + 1) % (len(_all_custom_guide_ids) + len(_bp.get("style_selections") or []))
                        brand_context = {
                            **brand_context,
                            "style_slug": _slug,
                            "custom_guide_v2_id": _custom_guide_id,
                            "custom_guide_v2_reference_image": custom_guide.get("original_image_url")
                        }
                        print(f"🎨 Custom V2 guide [{custom_guide.get('name')}] applied for this image (next index: {_next_index})")

                        # Update rotation index
                        await db["brand_profiles"].update_one(
                            _style_profile_scope,
                            {"$set": {_rotation_field_path: _next_index}}
                        )
                else:
                    # V1: Use prompt fragment
                    custom_guide = await CustomVisualGuideService.get_guide_detail(_custom_guide_id, db)
                    if custom_guide:
                        _fragment = custom_guide.get("prompt_fragment", "")
                        _slug = f"custom_{_custom_guide_id[:8]}"
                        _next_index = (_rotation_index + 1) % (len(_all_custom_guide_ids) + len(_bp.get("style_selections") or []))
                        brand_context = {**brand_context, "style_prompt_fragment": _fragment, "style_slug": _slug, "custom_guide_id": _custom_guide_id}
                        print(f"🎨 Custom V1 guide [{custom_guide.get('name')}] applied for this image (next index: {_next_index})")

                        # Track V1 usage
                        await CustomVisualGuideService.track_guide_usage(_custom_guide_id, False, db)

                        # Update rotation index
                        await db["brand_profiles"].update_one(
                            _style_profile_scope,
                            {"$set": {_rotation_field_path: _next_index}}
                        )
            else:
                # Fallback to library style rotation
                _style_selections = _bp.get("style_selections") or []
                _style_prompt_fragments = _bp.get("style_prompt_fragments") or []
                _rotation_index = int(_bp.get("style_rotation_index") or 0)
                _industry = _bp.get("industry") or brand_context.get("industry", "")

                _slug, _fragment, _next_index = pick_next_style(
                    _style_selections, _rotation_index, _industry, _style_prompt_fragments
                )

                if _fragment:
                    brand_context = {**brand_context, "style_prompt_fragment": _fragment, "style_slug": _slug}
                    print(f"🎨 Style [{_slug}] applied for this image (next index: {_next_index})")
                    # Persist incremented rotation index
                    await db["brand_profiles"].update_one(
                        _style_profile_scope,
                        {"$set": {_rotation_field_path: _next_index}},
                    )

        # For story posts pass image_type="story" so we get 1080x1920 dimensions
        image_type = "story" if post_type == "story" else "post_image"

        # ========== REFERENCE IMAGE vs V2 GUIDE PRIORITY ==========
        # If the user attaches their OWN reference photo to this post while a
        # V2 guide is also selected, don't discard the guide — clean the
        # photo up the same way the standard flow does (background removal),
        # then run it through the guide's OWN generation logic below, using
        # this cleaned-up photo in place of the guide's own stored one. The
        # guide's full style (medium/mood/color/etc.) still applies exactly
        # as it does for a guide-only generation — only the subject content
        # comes from the upload instead. The guide's OWN stored reference
        # photo is untouched either way — this only fires when the caller
        # supplies a second, separate photo.
        v2_guide_id = brand_context.get("custom_guide_v2_id")
        v2_override_reference_image = None

        if reference_image and v2_guide_id:
            try:
                from app.utils.background_removal import remove_background
                v2_override_reference_image = await remove_background(reference_image, method="auto")
                print(f"📸🎨 Reference image + V2 guide both present — cleaned up upload, applying guide's style to it")
            except Exception as e:
                print(f"⚠️ Background removal failed for guide+reference combo ({e}) — using original upload")
                v2_override_reference_image = reference_image
        elif reference_image:
            # User explicitly uploaded reference image, no V2 guide selected —
            # use standard generation flow with reference image as before.
            print(f"📸 User reference image detected - using standard generation")
            v2_guide_id = None  # Override V2 guide when reference image is provided

        if v2_guide_id:
            print(f"🎨 V2 CUSTOM GUIDE DETECTED - Using pure style cloning")
            print(f"V2 Guide ID: {v2_guide_id}")

            from app.agents.social_media_manager.services.custom_visual_guide_v2_service import CustomVisualGuideV2Service

            # Style cloning with the brand's real identity — the art-director
            # meta-prompt maps the reference's color STRATEGY onto these colors
            # (and describes the logo/font/tone), so omitting them here doesn't
            # mean "no color guidance" — it means the template's hardcoded
            # fallback colors (#000000/#FFFFFF/#FF0000) get used instead, which
            # is why V2 renders used to come out black/white/red regardless of
            # the brand's actual palette.
            minimal_brand_context = {
                "brand_name": brand_context.get("brand_name", ""),
                "logo_url": brand_context.get("logo_url", ""),
                "logo_position": brand_context.get("logo_position", "bottom_right"),
                "logo_size": brand_context.get("logo_size", "small"),
                "logo_description": brand_context.get("logo_description", "brand logo"),
                "brand_colors": brand_context.get("brand_colors") or [],
                "font_style": brand_context.get("font_style") or brand_context.get("primary_font", ""),
                "tone": brand_context.get("brand_voice") or brand_context.get("tone", "professional"),
                "default_link": brand_context.get("default_link", ""),
            }

            # Extract headline/subtext/cta from content if available
            headline = content.split("\n")[0] if content else seed_content[:50]
            subtext = content.split("\n")[1] if "\n" in content else ""

            # Get CTA - check override_cta first, then cta_styles with round-robin, then default_link
            override_cta = brand_context.get("override_cta")
            if override_cta:
                cta = override_cta
            else:
                cta_rotation_index = int(brand_context.get("cta_rotation_index", 0) or 0)
                cta, next_index = _pick_rotating_cta(
                    brand_context.get("cta_styles"), cta_rotation_index, brand_context.get("default_link")
                )
                if next_index != cta_rotation_index:
                    # Update for next time (will be saved by main flow)
                    brand_context["cta_rotation_index"] = next_index
                    print(f"🔄 V2 Guide CTA rotation: using '{cta}' (index {cta_rotation_index}), next: {next_index}")

            _v2_result = await CustomVisualGuideV2Service.generate_image_with_v2_guide(
                guide_id=v2_guide_id,
                seed_content=seed_content,
                brand_context=minimal_brand_context,  # Minimal context for pure cloning
                platform=platform,
                headline=headline,
                subtext=subtext,
                cta=cta,
                db=db,
                override_reference_image=v2_override_reference_image,
            )
            # generate_image_with_v2_guide() returns its own {"success", "image_url",
            # ...} shape (also used as-is by the standalone /custom-guides-v2/generate
            # endpoint) — normalize it to the {"status", "responseData", "responseMessage"}
            # shape the rest of this function expects from the standard generation flow.
            # Without this, every successful V2 generation read as a failure below
            # (status was never set on the raw V2 dict), so the real image was silently
            # discarded and the draft was marked image_failed even though generation
            # had already succeeded (confirmed live on production: "[V2] ✅ Image
            # generated successfully" immediately followed by "BG image gen failed... None").
            image_result = {
                "status": _v2_result.get("success", False),
                "responseData": {
                    "image_url": _v2_result.get("image_url"),
                    # Were dropped here even though generate_image_with_v2_guide
                    # now returns them — a V2-guide image could never have its
                    # logo moved, regardless of platform or brand, because this
                    # normalization step discarded the data before it ever
                    # reached the code below that saves it to the draft.
                    "background_image_url": _v2_result.get("background_image_url"),
                    "logo_placement": _v2_result.get("logo_placement"),
                },
                "responseMessage": None if _v2_result.get("success") else "V2 guide image generation failed",
            }
        else:
            # Standard generation flow (V1 guides or no custom guide)
            # Extract V2 reference image from brand_context if present (legacy fallback)
            # BUT: Don't override user's uploaded reference image
            if not reference_image:
                v2_reference_image = brand_context.get("custom_guide_v2_reference_image")
                if v2_reference_image:
                    reference_image = v2_reference_image
                    print(f"📸 Using V2 reference image (legacy): {reference_image[:80]}...")

            if use_true_compositing and reference_image:
                print(f"🧩 True compositing requested — pasting real product cutout instead of AI-redrawing it")
                image_result = await ImageContentService._generate_platform_image_composited(
                    platform=platform,
                    content=content,
                    seed_content=seed_content,
                    brand_context=brand_context,
                    reference_image=reference_image,
                    image_type=image_type,
                    slide_index=slide_index,
                    total_slides=total_slides,
                )
            else:
                image_result = await ImageContentService._generate_platform_image(
                    platform=platform,
                    content=content,
                    seed_content=seed_content,
                    brand_context=brand_context,
                    reference_image=reference_image,
                    reference_images=reference_images,
                    reference_image_meta=reference_image_meta,
                    image_type=image_type,
                    image_model=image_model,
                    slide_index=slide_index,
                    total_slides=total_slides,
                )

        if not image_result.get("status"):
            print(f"⚠️ BG image gen failed for draft {draft_id}: {image_result.get('responseMessage')}")
            if db is not None:
                if post_type == "carousel" and slide_index is not None:
                    await db["content_drafts"].update_one(
                        {"id": draft_id},
                        {"$set": {f"slides.{slide_index}.image_failed": True}},
                    )
                else:
                    await db["content_drafts"].update_one(
                        {"id": draft_id},
                        {"$set": {"image_failed": True, "updated_at": datetime.utcnow()}},
                    )
            return

        raw_url = image_result["responseData"]["image_url"]
        stored_url = raw_url

        # Upload base64 image to Cloudinary
        if raw_url and raw_url.startswith("data:"):
            print(f"🔄 Uploading image to Cloudinary for draft {draft_id}...")
            try:
                from app.utils.s3_upload import upload_base64
                stored_url = await upload_base64(raw_url, folder="uri-social/content-drafts")
                print(f"☁️  ✅ CLOUDINARY UPLOAD SUCCESS!")
                print(f"   📍 Draft ID: {draft_id}")
                print(f"   🔗 URL: {stored_url}")
            except Exception as upload_err:
                print(f"⚠️  ❌ CLOUDINARY UPLOAD FAILED!")
                print(f"   📍 Draft ID: {draft_id}")
                print(f"   ❌ Error: {upload_err}")

        final_url = stored_url if not stored_url.startswith("data:") else None

        # For a seamless (non-AI, no other side effects) logo reposition/resize
        # later, we need the logo-free background AND exactly where the logo
        # landed on it — both captured by the generation call above, before
        # this point. Upload the background the same way as the final image;
        # skip silently on any failure, since this only degrades "logo can be
        # repositioned later" for this one draft, not the draft itself.
        stored_background_url = None
        raw_background_url = (image_result.get("responseData") or {}).get("background_image_url")
        logo_placement = (image_result.get("responseData") or {}).get("logo_placement")
        if raw_background_url and raw_background_url.startswith("data:"):
            try:
                from app.utils.s3_upload import upload_base64 as _upload_bg
                stored_background_url = await _upload_bg(raw_background_url, folder="uri-social/content-draft-backgrounds")
            except Exception as bg_upload_err:
                print(f"⚠️  Background image upload failed for draft {draft_id} (logo will not be repositionable later): {bg_upload_err}")
                logo_placement = None

        print(f"[Canvas Editor DEBUG] final_url exists: {final_url is not None}, db exists: {db is not None}")
        if final_url:
            print(f"[Canvas Editor DEBUG] final_url value: {final_url[:100]}...")

        if final_url and db is not None:
            # ========== CANVAS EDITOR: LAYERED DOCUMENT GENERATION ==========
            # Check if canvas editor is enabled for this user
            canvas_doc = None
            try:
                user_id = brand_context.get("user_id", "")
                print(f"[Canvas Editor] Checking if enabled for user: {user_id}")

                _bp = await db["brand_profiles"].find_one(
                    {"user_id": user_id},
                    {"canvas_editor_enabled": 1}
                )
                canvas_enabled = _bp.get("canvas_editor_enabled", False) if _bp else False

                print(f"[Canvas Editor] Profile found: {_bp is not None}, Enabled: {canvas_enabled}")

                if canvas_enabled:
                    from app.agents.social_media_manager.services.layer_extraction_service import LayerExtractionService

                    print(f"[Canvas Editor] Feature enabled - extracting layers for draft {draft_id}")

                    # Build metadata to help GPT-4 Vision extract layers accurately
                    prompt_metadata = {
                        "seed_content": seed_content,
                        "brand_name": brand_context.get("brand_name", ""),
                        "logo_position": brand_context.get("logo_position", ""),
                        "visual_style": brand_context.get("style_slug", ""),
                    }

                    # Extract layers and create layered document
                    canvas_doc = await LayerExtractionService.extract_and_create_document(
                        image_url=final_url,
                        prompt_metadata=prompt_metadata,
                        canvas_width=1080,
                        canvas_height=1080
                    )

                    print(f"[Canvas Editor] ✅ Extracted {len(canvas_doc.get('layers', []))} layers for draft {draft_id}")

            except Exception as canvas_err:
                print(f"[Canvas Editor] ⚠️ Layer extraction failed for draft {draft_id}: {canvas_err}")
                # Continue without canvas document - not a critical failure
                canvas_doc = None

            # ========== SAVE TO DATABASE ==========
            if post_type == "carousel" and slide_index is not None:
                # Update the specific slide's image_url in the slides array
                update_fields = {
                    f"slides.{slide_index}.image_url": final_url,
                    f"slides.{slide_index}.image_failed": False,
                    "has_image": True,
                }
                if stored_background_url and logo_placement:
                    update_fields[f"slides.{slide_index}.background_image_url"] = stored_background_url
                    update_fields[f"slides.{slide_index}.logo_placement"] = logo_placement

                # Add canvas document to slide if generated
                if canvas_doc:
                    update_fields[f"slides.{slide_index}.document"] = canvas_doc
                    update_fields[f"slides.{slide_index}.document_version"] = 1

                result = await db["content_drafts"].update_one(
                    {"id": draft_id},
                    {"$set": update_fields}
                )
                print(f"✅ BG carousel slide {slide_index} image saved for draft {draft_id}: matched={result.matched_count}")

                # Save updated CTA rotation index to brand profile (for round-robin CTA rotation)
                # Only save once per carousel (not for every slide) - check if first slide
                if slide_index == 0 and brand_context.get("cta_rotation_index") is not None:
                    user_id = brand_context.get("user_id", "")
                    brand_id = brand_context.get("brand_id")
                    _cta_profile_scope = {"brand_id": brand_id} if brand_id else {"user_id": user_id}

                    await db["brand_profiles"].update_one(
                        _cta_profile_scope,
                        {"$set": {"cta_rotation_index": brand_context["cta_rotation_index"]}}
                    )
                    print(f"🔄 CTA rotation index updated to {brand_context['cta_rotation_index']}")
            else:
                # Regular post - save both image_url and document
                update_fields = {
                    "image_url": final_url,
                    "has_image": True
                }
                if stored_background_url and logo_placement:
                    update_fields["background_image_url"] = stored_background_url
                    update_fields["logo_placement"] = logo_placement

                # Add canvas document if generated
                if canvas_doc:
                    update_fields["document"] = canvas_doc
                    update_fields["document_version"] = 1
                    update_fields["preview_url"] = final_url  # Use generated image as preview

                result = await db["content_drafts"].update_one(
                    {"id": draft_id},
                    {"$set": update_fields}
                )
                print(f"✅ BG image saved for draft {draft_id}: matched={result.matched_count}")
                if canvas_doc:
                    print(f"✅ Canvas document saved for draft {draft_id} with {len(canvas_doc.get('layers', []))} layers")

                # Save updated CTA rotation index to brand profile (for round-robin CTA rotation)
                if brand_context.get("cta_rotation_index") is not None:
                    user_id = brand_context.get("user_id", "")
                    brand_id = brand_context.get("brand_id")
                    _cta_profile_scope = {"brand_id": brand_id} if brand_id else {"user_id": user_id}

                    await db["brand_profiles"].update_one(
                        _cta_profile_scope,
                        {"$set": {"cta_rotation_index": brand_context["cta_rotation_index"]}}
                    )
                    print(f"🔄 CTA rotation index updated to {brand_context['cta_rotation_index']}")
        else:
            if post_type == "carousel" and slide_index is not None:
                # Mark slide as failed
                await db["content_drafts"].update_one(
                    {"id": draft_id},
                    {"$set": {f"slides.{slide_index}.image_failed": True}},
                )
            elif db is not None:
                await db["content_drafts"].update_one(
                    {"id": draft_id},
                    {"$set": {"image_failed": True, "updated_at": datetime.utcnow()}},
                )
            print(f"⚠️  BG image not saved for draft {draft_id} (no public URL)")

    except Exception as e:
        # Mark slide (or whole draft) as failed on exception, so the UI stops
        # showing the shimmer forever instead of silently leaving has_image=True.
        if db is not None:
            try:
                if post_type == "carousel" and slide_index is not None:
                    await db["content_drafts"].update_one(
                        {"id": draft_id},
                        {"$set": {f"slides.{slide_index}.image_failed": True}},
                    )
                else:
                    await db["content_drafts"].update_one(
                        {"id": draft_id},
                        {"$set": {"image_failed": True, "updated_at": datetime.utcnow()}},
                    )
            except Exception:
                pass
        print(f"❌ BG image task error for draft {draft_id}: {e}\n{traceback.format_exc()}")


async def publish_content_background(db: AsyncIOMotorDatabase, user_id: str, draft_ids: List[str]):
    """Background task for immediate content publishing"""
    try:
        result = await ApprovalWorkflowService._trigger_immediate_publishing(
            db=db,
            user_id=user_id,
            draft_ids=draft_ids
        )
        print(f"✅ Background publishing completed: {result}")
        
    except Exception as e:
        print(f"❌ Background publishing failed: {str(e)}")

async def _run_auto_generate_background(user_id: str, db: AsyncIOMotorDatabase, brand_id: Optional[str] = None):
    """Background wrapper for auto-content generation (returns result via logs)."""
    try:
        result = await AutoContentService.generate_for_user(user_id, db, brand_id)
        print(f"✅ Auto-generate complete for user={user_id} brand={brand_id}: {result}")
    except Exception as e:
        print(f"❌ Auto-generate failed for user={user_id} brand={brand_id}: {e}")


async def _generate_blog_image_bg(
    draft_id: str,
    title: str,
    topic: str,
    tone: str,
    industry: str,
    brand_colors: List[str],
    db: AsyncIOMotorDatabase
):
    """
    Background task: generate featured image for blog post and update draft in DB
    """
    try:
        print(f"\n{'='*60}")
        print(f"🎨 BACKGROUND: Generating blog featured image")
        print(f"Draft ID: {draft_id}")
        print(f"{'='*60}\n")

        # Generate image using ImageContentService
        image_result = await ImageContentService.generate_blog_featured_image(
            title=title,
            topic=topic,
            tone=tone,
            industry=industry,
            brand_colors=brand_colors
        )

        if not image_result.get("success"):
            print(f"⚠️ BG blog image generation failed for draft {draft_id}")
            return

        raw_url = image_result["url"]
        stored_url = raw_url

        # Upload base64 image to Cloudinary
        if raw_url and raw_url.startswith("data:"):
            print(f"🔄 Uploading blog image to Cloudinary for draft {draft_id}...")
            try:
                from app.utils.s3_upload import upload_base64
                stored_url = await upload_base64(raw_url, folder="uri-social/blog-images")
                print(f"☁️  ✅ CLOUDINARY UPLOAD SUCCESS!")
                print(f"   📍 Draft ID: {draft_id}")
                print(f"   🔗 URL: {stored_url}")
            except Exception as e:
                print(f"❌ Cloudinary upload failed for blog image: {str(e)}")
                print(f"   Storing base64 data URL instead")

        # Update blog draft with featured image
        blog_drafts_collection = db["blog_drafts"]

        await blog_drafts_collection.update_one(
            {"id": draft_id},
            {
                "$set": {
                    "featured_image_url": stored_url,
                    "updated_at": datetime.utcnow()
                }
            }
        )

        print(f"✅ Blog featured image saved to blog_drafts {draft_id}")

    except Exception as e:
        print(f"❌ Background blog image generation error for draft {draft_id}: {str(e)}")
        import traceback
        traceback.print_exc()


# This can be set up as a periodic background task
async def scheduled_content_publisher(db: AsyncIOMotorDatabase):
    """Periodic task to publish scheduled content"""
    try:
        result = await ApprovalWorkflowService.publish_scheduled_content(db=db)
        if result.get("published_count", 0) > 0:
            print(f"✅ Published {result['published_count']} scheduled posts")

    except Exception as e:
        print(f"❌ Scheduled publishing failed: {str(e)}")


@router.post("/publish-scheduled")
async def trigger_publish_scheduled(
    request: Request,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """
    Cron endpoint — called every 5 minutes to check and update scheduled posts.
    Protected by X-Cron-Secret header.
    """
    from app.core.shared_secret import require_cron_secret
    require_cron_secret(request)

    result = await ApprovalWorkflowService.publish_scheduled_content(db=db)
    return result


async def _video_brand_context(ctx: dict, db: AsyncIOMotorDatabase) -> Dict[str, Any]:
    """The whole Brand Playbook of the brand the user is working in (their own, or the agency client they
    switched to), in the shape the Brand Brief reads. Video scripts used to get only name, industry, colours,
    voice and region, so the owner's rules, audience, offer and promotions never reached them."""
    profile_result = await BrandProfileService.get(ctx["user_id"], db, brand_id=ctx["brand_id"])
    profile_data = (profile_result.get("responseData") or {}) if profile_result.get("status") else {}
    return BrandProfileService.to_brand_context(profile_data)


@router.post("/generate-storyboard")
async def generate_storyboard(
    request: StoryboardRequest,
    background_tasks: BackgroundTasks,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """
    Generate a GPT-4o Vision video storyboard from brand images.

    Accepts up to 5 base64 image data URLs plus optional creative direction text.
    Returns a structured storyboard JSON with per-scene video prompts, motion
    descriptions, reference image indices, and optional text overlays.

    Job-based (returns a job_id immediately, poll GET /storyboard-job/{job_id})
    rather than the plain blocking call this used to be — that made this one
    specific step (unlike frame/video generation, already job_id-based) lose
    all in-flight work on a refresh. Mirrors generate-creative-storyboard's own
    identical fix. See VideoStoryboardService.create_storyboard_job/
    run_storyboard_job.
    """
    brand_context = await _video_brand_context(ctx, db)

    from app.agents.social_media_manager.services.video_storyboard_service import VideoStoryboardService

    job_id = await VideoStoryboardService.create_storyboard_job(ctx.get("user_id"))
    background_tasks.add_task(
        VideoStoryboardService.run_storyboard_job,
        job_id,
        request.brand_images,
        request.optional_text,
        brand_context,
        request.target_platform,
        request.target_duration_seconds,
        request.video_style,
    )

    return UriResponse.get_single_data_response("storyboard_job", {"job_id": job_id, "status": "generating"})


@router.get("/storyboard-job/{job_id}")
async def get_storyboard_job(
    job_id: str,
    token: dict = Depends(JWTBearer()),
):
    """Poll for storyboard-script generation progress (Upload Images flow)."""
    from app.agents.social_media_manager.services.video_storyboard_service import VideoStoryboardService

    user_id = _get_user_id(token)

    job = _own_job(await VideoStoryboardService.get_storyboard_job(job_id), user_id, legacy_ok=True)
    if not job:
        raise HTTPException(status_code=404, detail="Storyboard job not found")

    return UriResponse.get_single_data_response("storyboard_job", job)


@router.post("/generate-video-from-storyboard")
async def generate_video_from_storyboard(
    request: VideoFromStoryboardRequest,
    background_tasks: BackgroundTasks,
    token: dict = Depends(flexible_token),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
):
    """
    Start video generation for every scene in a storyboard, routed by outcome
    (engineering brief §2/§4) rather than a caller-chosen model — e.g.
    "quick_video" routes to H3 Max Turbo with PixVerse V6 as its fallback.
    Returns a job_id immediately. Poll GET /video-job/{job_id} for progress.
    """
    from app.agents.social_media_manager.services.video_generation_service import (
        VideoGenerationService,
    )

    from app.agents.social_media_manager.services import video_generation_billing as billing
    from app.agents.social_media_manager.services.video_pricing import PricingError
    from app.agents.social_media_manager.services.video_generation_service import get_job

    user_id = _get_user_id(token) or ""

    # Credits are taken BEFORE any provider work starts (and the price comes from the scenes we are about to
    # render, never from the client). A no-op while VIDEO_GENERATION_BILLING_MODE is "off".
    try:
        started = await billing.start(
            user_id, request.storyboard, request.outcome, request.avatar_voice, idempotency_key
        )
    except PricingError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except billing.BillingDeclined as e:
        return JSONResponse(
            status_code=402,
            content={"status": False, "responseCode": 402, "responseMessage": e.message, "responseData": e.details},
        )

    if started["existing"]:
        # The same request was already accepted (a double click, a retry): same job, nobody charged again.
        existing = await get_job(started["job_id"]) or {}
        return UriResponse.get_single_data_response(
            "video_job",
            {"job_id": started["job_id"], "status": existing.get("status", "queued"),
             "total_scenes": existing.get("total_scenes", len(request.storyboard.get("scenes", []))),
             "billing": started["billing"]},
        )

    try:
        job_id = await VideoGenerationService.create_job(
            request.storyboard, request.outcome, request.avatar_voice,
            job_id=started["job_id"], user_id=user_id, billing=started["billing"],
        )
    except Exception:
        # The job could not even be created after the credits were taken: give them straight back.
        await billing.settle(started["job_id"], job={"total_scenes": len(request.storyboard.get("scenes", [])), "clips": []})
        raise
    background_tasks.add_task(
        VideoGenerationService.run_job_and_settle,
        job_id,
        request.storyboard,
        request.brand_images,
        request.outcome,
        request.avatar_voice,
    )
    payload = {"job_id": job_id, "status": "queued", "total_scenes": len(request.storyboard.get("scenes", []))}
    if started["billing"]:
        payload["billing"] = started["billing"]
    return UriResponse.get_single_data_response("video_job", payload)


@router.post("/video-quote")
async def video_quote(
    request: VideoFromStoryboardRequest,
    token: dict = Depends(JWTBearer()),
):
    """
    What this storyboard would cost to render, in credits, and whether the customer can afford it. The same
    server-side calculation the charge uses, so the price shown is the price taken. When video billing is off
    this returns {"billing": "off"} and the UI shows no price.
    """
    from app.agents.social_media_manager.services import video_generation_billing as billing
    from app.agents.social_media_manager.services.video_pricing import PricingError

    user_id = _get_user_id(token) or ""
    try:
        quoted = await billing.quote(user_id, request.storyboard, request.outcome, request.avatar_voice)
    except PricingError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return UriResponse.get_single_data_response("video_quote", quoted)


@router.get("/video-job/{job_id}")
async def get_video_job(
    job_id: str,
    token: dict = Depends(flexible_token),
):
    """
    Poll for video generation progress.
    status: queued | generating | complete | failed
    current_scene: which scene is being generated right now (1-based)
    clips: completed clips so far (grows as each scene finishes)
    """
    from app.agents.social_media_manager.services.video_generation_service import get_job

    user_id = _get_user_id(token)

    job = _own_job(await get_job(job_id), user_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    # What was charged and what came back, so the screen can show it. Absent when the job was not charged.
    from app.agents.social_media_manager.services import video_generation_billing as billing

    job.pop("user_id", None)
    charged = await billing.for_job(job_id)
    if charged:
        job["billing"] = charged
    else:
        job.pop("billing", None)

    return UriResponse.get_single_data_response("video_job", job)


@router.post("/generate-storyboard-frames")
async def generate_storyboard_frames(
    request: StoryboardFramesRequest,
    background_tasks: BackgroundTasks,
    token: dict = Depends(flexible_token),
):
    """
    Start background generation of a unique frame image for each storyboard scene.
    Returns a job_id immediately. Poll GET /storyboard-frame-job/{job_id} for progress.
    """
    from app.agents.social_media_manager.services.video_storyboard_service import VideoStoryboardService

    user_id = _get_user_id(token)

    job_id = await VideoStoryboardService.create_frame_job(request.scenes, user_id)
    background_tasks.add_task(VideoStoryboardService.run_frame_job, job_id, request.scenes, request.brand_images)

    return UriResponse.get_single_data_response(
        "frame_job",
        {"job_id": job_id, "status": "generating", "total_scenes": len(request.scenes)},
    )


@router.get("/storyboard-frame-job/{job_id}")
async def get_storyboard_frame_job(
    job_id: str,
    token: dict = Depends(flexible_token),
):
    """Poll for storyboard frame image generation progress."""
    from app.agents.social_media_manager.services.video_storyboard_service import VideoStoryboardService

    user_id = _get_user_id(token)

    job = _own_job(await VideoStoryboardService.get_frame_job(job_id), user_id, legacy_ok=True)
    if not job:
        raise HTTPException(status_code=404, detail="Frame job not found")

    return UriResponse.get_single_data_response("frame_job", job)


@router.post("/generate-creative-storyboard")
async def generate_creative_storyboard(
    request: CreativeStoryboardRequest,
    background_tasks: BackgroundTasks,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_active_brand_context),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
):
    """
    "Describe it" flow: write a creative_direction + scene-by-scene script
    from a free-text brief (reference images optional, unlike /generate-
    storyboard which requires 1-5). Frame images come from a separate call
    to /generate-creative-frames below; once scenes carry frame_image_url,
    the existing outcome-routed /generate-video-from-storyboard pipeline
    picks up completely unchanged.

    Job-based (returns a job_id immediately, poll GET /creative-storyboard-
    job/{job_id}) rather than the plain blocking call this used to be — that
    made this one specific step (unlike frame/video generation, already
    job_id-based) lose all in-flight work on a refresh, with nothing to
    resume. See VideoCreativeService.create_storyboard_job/run_storyboard_job.
    """
    brand_context = await _video_brand_context(ctx, db)

    from app.agents.social_media_manager.services import video_generation_billing as billing
    from app.agents.social_media_manager.services.video_creative_service import VideoCreativeService

    # Every storyboard run costs credits, taken BEFORE any writing starts (a no-op while billing is "off").
    # Rewriting from an edited creative direction comes through here too, so it is charged like any other run.
    try:
        started = await billing.start_storyboard(ctx["user_id"], idempotency_key)
    except billing.BillingDeclined as e:
        return JSONResponse(
            status_code=402,
            content={"status": False, "responseCode": 402, "responseMessage": e.message, "responseData": e.details},
        )

    if started["existing"]:
        # The same request was already accepted (a double click, a retry): same job, nobody charged again.
        existing = await VideoCreativeService.get_storyboard_job(started["job_id"]) or {}
        return UriResponse.get_single_data_response(
            "storyboard_job",
            {"job_id": started["job_id"], "status": existing.get("status", "generating"), "billing": started["billing"]},
        )

    try:
        job_id = await VideoCreativeService.create_storyboard_job(started["job_id"], ctx.get("user_id"))
    except Exception:
        # The job could not even be created after the credit was taken: give it straight back.
        await billing.settle_storyboard(started["job_id"], False)
        raise
    background_tasks.add_task(
        VideoCreativeService.run_storyboard_job,
        job_id,
        request.brief,
        request.reference_images,
        brand_context,
        request.target_platform,
        request.target_duration_seconds,
        request.video_style,
        request.creative_direction_override,
    )

    payload = {"job_id": job_id, "status": "generating"}
    if started["billing"]:
        payload["billing"] = started["billing"]
    return UriResponse.get_single_data_response("storyboard_job", payload)


@router.get("/storyboard-quote")
async def storyboard_quote(
    token: dict = Depends(JWTBearer()),
):
    """What writing a storyboard costs, and whether the customer can afford it. {"billing": "off"} when video
    billing is off, and the UI shows no price."""
    from app.agents.social_media_manager.services import video_generation_billing as billing

    user_id = _get_user_id(token) or ""
    return UriResponse.get_single_data_response("storyboard_quote", await billing.quote_storyboard(user_id))


@router.get("/creative-storyboard-job/{job_id}")
async def get_creative_storyboard_job(
    job_id: str,
    token: dict = Depends(JWTBearer()),
):
    """Poll for "describe it" storyboard-script generation progress."""
    from app.agents.social_media_manager.services.video_creative_service import VideoCreativeService

    user_id = _get_user_id(token)

    job = _own_job(await VideoCreativeService.get_storyboard_job(job_id), user_id, legacy_ok=True)
    if not job:
        raise HTTPException(status_code=404, detail="Storyboard job not found")

    # What was charged and what came back. Absent when this run was not charged.
    from app.agents.social_media_manager.services import video_generation_billing as billing
    charged = await billing.for_job(job_id)
    if charged:
        job = {**job, "billing": charged}

    return UriResponse.get_single_data_response("storyboard_job", job)


@router.post("/generate-creative-frames")
async def generate_creative_frames(
    request: CreativeFramesRequest,
    background_tasks: BackgroundTasks,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_active_brand_context),
):
    """
    Start background generation of consistent frame images for a creative
    storyboard's scenes — each scene chains off the previous scene's own
    generated image (or a user reference image for scene 1, or a from-
    scratch generation if neither exists) rather than editing a fixed
    uploaded photo by index. Writes to the SAME job collection as /generate-
    storyboard-frames, so GET /storyboard-frame-job/{job_id} above polls
    this too — no separate polling endpoint needed.
    """
    from app.agents.social_media_manager.services.video_creative_service import VideoCreativeService

    # The scene images are drawn knowing whose video this is: its colours, and no invented brand names.
    brand_context = await _video_brand_context(ctx, db)

    job_id = await VideoCreativeService.create_frame_job(request.scenes, ctx.get("user_id"))
    background_tasks.add_task(
        VideoCreativeService.run_frame_job, job_id, request.scenes, request.reference_images, brand_context
    )

    return UriResponse.get_single_data_response(
        "frame_job",
        {"job_id": job_id, "status": "generating", "total_scenes": len(request.scenes)},
    )


class MergeVideoRequest(BaseModel):
    use_logo: bool = True  # the owner can switch their Brand Playbook logo off for a video


@router.post("/merge-video-job/{job_id}")
async def merge_video_job(
    job_id: str,
    token: dict = Depends(flexible_token),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
    request: Optional[MergeVideoRequest] = None,
):
    """
    Merge all completed clips from a finished video job into a single video.
    Returns the merged Cloudinary video URL.
    """
    from app.agents.social_media_manager.services.video_generation_service import get_job
    from app.agents.social_media_manager.services.video_merge_service import VideoMergeService

    user_id = _get_user_id(token)

    job = _own_job(await get_job(job_id), user_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.get("status") != "complete":
        raise HTTPException(status_code=400, detail="Job is not complete yet")

    done = [c for c in job.get("clips", []) if c.get("video_url")]
    clip_urls = [c["video_url"] for c in done]
    if not clip_urls:
        raise HTTPException(status_code=400, detail="No completed clips to merge")

    # The owner's logo from the Brand Playbook goes on the finished video, unless they switched it off.
    from app.agents.social_media_manager.services.video_logo_overlay import logo_from_brand_context
    logo = None
    if request is None or request.use_logo:
        try:
            logo = logo_from_brand_context(await _video_brand_context(ctx, db))
        except Exception as e:
            print(f"[VideoMerge] could not read the brand's logo, merging without it: {e}")

    # Whatever goes wrong must leave as a proper error response. An exception that escapes here becomes a bare 500
    # from outside the CORS layer, which the browser reports as a "CORS error" and hides the real reason.
    from app.agents.social_media_manager.services.video_merge_service import VideoMergeError
    try:
        # Each scene's on-screen text is drawn onto its clip here, sharply, rather than baked into the picture.
        merged_url = await VideoMergeService.merge_clips(clip_urls, [c.get("text_overlay") for c in done], logo)
    except VideoMergeError as e:
        print(f"[VideoMerge] job {job_id}: {e}", flush=True)
        raise HTTPException(status_code=502, detail=f"The video could not be merged: {e}. Please try again.")
    except subprocess.CalledProcessError as e:
        print(f"[VideoMerge] job {job_id}: ffmpeg failed: {(e.stderr or b'').decode(errors='replace')[-600:]}", flush=True)
        raise HTTPException(status_code=500, detail="The video could not be merged (the video tool failed). Please try again.")
    except Exception as e:
        print(f"[VideoMerge] job {job_id}: unexpected {type(e).__name__}: {e}", flush=True)
        raise HTTPException(status_code=500, detail="The video could not be merged. Please try again.")

    return UriResponse.get_single_data_response("merged_video", {"merged_video_url": merged_url})


class SaveVideoDraftRequest(BaseModel):
    merged_video_url: str
    caption: str = ""
    platforms: List[str] = Field(default_factory=list)


class GenerateVideoCaptionRequest(BaseModel):
    storyboard: Dict[str, Any]
    platform: str = "instagram"  # instagram | facebook | tiktok | linkedin


@router.post("/generate-video-caption")
async def generate_video_caption(
    request: GenerateVideoCaptionRequest,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """
    Generate a platform-optimised caption for a merged video, written from what the video is actually about
    (its creative direction and each scene's on-screen text and spoken line) and from the Brand Playbook of the
    brand the user is working in, then finished with the Playbook's word rules and call to action.
    Moved off gpt-4o onto Gemini 3.5 Flash-Lite (same reasoning as generate_storyboard in
    video_storyboard_service.py) — a pure short-text write with no image input.
    """
    from google.genai import types as _genai_types
    from app.agents.social_media_manager.services import video_caption
    from app.agents.social_media_manager.services.video_storyboard_service import _gemini_client

    if not _gemini_client:
        raise HTTPException(status_code=503, detail="Caption generation is not configured.")

    brand_context = await _video_brand_context(ctx, db)
    target_platform = request.platform or request.storyboard.get("target_platform", "instagram")
    prompt = video_caption.build_prompt(request.storyboard, target_platform, brand_context)

    loop = asyncio.get_running_loop()
    try:
        response = await loop.run_in_executor(
            None,
            lambda: _gemini_client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=prompt,
                config=_genai_types.GenerateContentConfig(temperature=0.8, max_output_tokens=600),
            ),
        )
    except Exception as e:
        print(f"[VideoCaption] generation error: {e}", flush=True)
        raise HTTPException(status_code=503, detail="Failed to generate caption.")
    caption = video_caption.finish((response.text or "").strip(), brand_context)
    return UriResponse.get_single_data_response("caption", {"caption": caption})


@router.post("/video-drafts")
async def save_video_draft(
    request: SaveVideoDraftRequest,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """Save a merged video as a draft for later posting, in the brand it was made for.

    Video drafts used to be saved without a brand. In an agency client's brand the
    Library didn't list them with that brand's posts (it lists by brand), so a video
    saved for a client only turned up at the very bottom of the list, and it would
    have been posted with the personal account's connections, not the client's."""
    user_id = ctx["user_id"]
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    from datetime import datetime, timezone
    import uuid as _uuid

    now = datetime.now(timezone.utc).isoformat()
    platforms = request.platforms if request.platforms else ["instagram"]
    request_id = _uuid.uuid4().hex

    docs = []
    for platform in platforms:
        draft_id = _uuid.uuid4().hex
        docs.append({
            "id": draft_id,
            "draft_id": draft_id,
            "request_id": request_id,
            # The video screens name a target "instagram_reels" / "facebook_reels", but a draft's `platform`
            # is the network, which is what the connections, the Library's "is it connected" check and the
            # approval/scheduling path all look up. `platforms` keeps the name the screen sent.
            "platform": video_draft_platform(platform),
            "platforms": [platform],
            "user_id": user_id,
            "brand_id": ctx["brand_id"],
            "media_type": "video",
            "video_url": request.merged_video_url,
            "content": request.caption,
            "status": "draft",
            "post_type": "reel",
            "created_at": now,
        })

    await db["content_drafts"].insert_many(docs)

    for doc in docs:
        doc.pop("_id", None)
    return UriResponse.get_single_data_response("video_draft", docs[0])


@router.get("/video-drafts")
async def list_video_drafts(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    ctx: dict = Depends(get_flexible_brand_context),
):
    """The active brand's saved video drafts (the same brand rule as the Library)."""
    user_id = ctx["user_id"]
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    drafts = await db["content_drafts"].find(
        {**_brand_scope(user_id, ctx["brand_id"]), "media_type": "video"},
        {"_id": 0},
    ).sort("created_at", -1).to_list(length=50)

    return UriResponse.get_single_data_response("video_drafts", drafts)


@router.post("/publish-video-draft")
async def publish_video_draft(
    request: PublishVideoDraftRequest,
    background_tasks: BackgroundTasks,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    Start async publishing of a saved video draft to Instagram Reels or Facebook.
    Returns a job_id immediately. Poll GET /video-publish-job/{job_id} for status.
    """
    from app.agents.social_media_manager.services.video_publish_service import VideoPublishService

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    # Only Instagram, Facebook, and TikTok supported
    SUPPORTED = {"instagram_reels", "facebook_reels", "tiktok"}
    if request.platform not in SUPPORTED:
        raise HTTPException(status_code=400, detail=f"Platform '{request.platform}' is not yet supported. Supported: {', '.join(SUPPORTED)}")

    # Load the draft
    draft = await db["content_drafts"].find_one(
        {"id": request.draft_id, "user_id": user_id, "media_type": "video"},
        {"_id": 0},
    )
    if not draft:
        raise HTTPException(status_code=404, detail="Video draft not found")

    video_url = draft.get("video_url")
    if not video_url:
        raise HTTPException(status_code=400, detail="Draft has no video URL")

    caption = request.caption if request.caption is not None else (draft.get("content") or "")

    tiktok_settings = None
    if request.platform == "tiktok" and request.tiktok:
        from app.agents.social_media_manager.services.tiktok_direct_service import TikTokPostSettings
        tiktok_settings = TikTokPostSettings(**request.tiktok.model_dump())
        # The title the user edited on the Post to TikTok screen is the caption.
        caption = tiktok_settings.title

    # Resolve connection.
    # instagram_reels → look for "instagram" direct connection
    # facebook_reels  → look for "facebook" first; fall back to "instagram" because the
    #                   Instagram OAuth flow stores a Facebook Page access token that can
    #                   also be used to post videos to the Facebook Page.
    # tiktok          → prefer a direct-OAuth "tiktok" account (FILE_UPLOAD, bypasses
    #                   Outstand); fall back to an Outstand-connected one.
    # The draft's brand decides the account: a client's video goes to the client's Page.
    brand_id = draft.get("brand_id")
    if request.platform == "instagram_reels":
        conn = await _brand_connection(
            db, user_id, brand_id, {"platform": "instagram"},
            {"_id": 0, "page_access_token": 1, "ig_user_id": 1},
        )
        if not conn or not conn.get("page_access_token"):
            raise HTTPException(status_code=400, detail="No connected Instagram account found. Please connect your account first.")
        if not conn.get("ig_user_id"):
            raise HTTPException(status_code=400, detail="Instagram account missing ig_user_id. Please reconnect.")
    elif request.platform == "tiktok":
        # The post goes out however the account was connected: directly through TikTok
        # login, or through Outstand. Either way the Post to TikTok screen's choices
        # (privacy, interactions, disclosure) are required — nothing is defaulted.
        _conn_type, conn = await _resolve_tiktok_connection(db, user_id, brand_id)
        if not conn:
            raise HTTPException(
                status_code=400,
                detail="No connected TikTok account found. Connect one in Connected Accounts first.",
            )
        if not request.tiktok:
            raise HTTPException(status_code=400, detail="TikTok post settings are required (privacy level, interactions).")
    else:  # facebook_reels
        conn = await _brand_connection(
            db, user_id, brand_id, {"platform": "facebook"}, {"_id": 0, "page_access_token": 1},
        )
        if not conn or not conn.get("page_access_token"):
            # Fall back to Instagram connection — its page_access_token is a Facebook Page token
            conn = await _brand_connection(
                db, user_id, brand_id, {"platform": "instagram"}, {"_id": 0, "page_access_token": 1},
            )
        if not conn or not conn.get("page_access_token"):
            raise HTTPException(status_code=400, detail="No connected Facebook or Instagram account found. Connect Instagram to enable Facebook posting.")

    job_id = await VideoPublishService.create_job(request.draft_id, request.platform, user_id)
    background_tasks.add_task(
        VideoPublishService.run_job,
        job_id,
        request.draft_id,
        request.platform,
        video_url,
        caption,
        conn,
        db,
        tiktok_settings,
        instagram_audio=draft.get("instagram_audio") if request.platform == "instagram_reels" else None,
    )

    return UriResponse.get_single_data_response("publish_job", {"job_id": job_id})


@router.post("/publish-tiktok-photo-draft")
async def publish_tiktok_photo_draft(
    request: PublishTikTokPhotoDraftRequest,
    background_tasks: BackgroundTasks,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
):
    """
    Direct-post an image / carousel draft to TikTok with the user's choices from
    the Post to TikTok screen (privacy, comments, disclosure). Returns a job_id
    immediately; poll GET /video-publish-job/{job_id} for status.
    """
    from app.agents.social_media_manager.services import tiktok_media_proxy
    from app.agents.social_media_manager.services.tiktok_direct_service import TikTokPostSettings
    from app.agents.social_media_manager.services.video_publish_service import VideoPublishService

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    draft = await db["content_drafts"].find_one({"id": request.draft_id, "user_id": user_id}, {"_id": 0})
    if not draft:
        raise HTTPException(status_code=404, detail="Draft not found")
    if draft.get("platform") != "tiktok":
        raise HTTPException(status_code=400, detail="This draft isn't a TikTok post.")
    if draft.get("video_url"):
        raise HTTPException(status_code=400, detail="This is a video post; publish it from Saved Video Drafts.")

    image_count = len(tiktok_media_proxy.draft_image_sources(draft))
    if image_count == 0:
        raise HTTPException(status_code=400, detail="This post has no image to publish.")

    conn_type, conn = await _resolve_tiktok_connection(db, user_id, draft.get("brand_id"))
    if not conn:
        raise HTTPException(
            status_code=400,
            detail="No connected TikTok account found. Connect one in Connected Accounts first.",
        )

    tiktok_settings = TikTokPostSettings(**request.tiktok.model_dump())
    # Signed links on our own API: TikTok pulls from them directly (direct connections,
    # which need a verified domain), and Outstand re-hosts from them (Outstand ones).
    image_urls = tiktok_media_proxy.signed_urls(request.draft_id, image_count)

    job_id = await VideoPublishService.create_job(request.draft_id, "tiktok", user_id)
    runner = (
        VideoPublishService.run_tiktok_photo_job
        if conn_type == "direct"
        else VideoPublishService.run_tiktok_photo_job_outstand
    )
    background_tasks.add_task(
        runner,
        job_id,
        request.draft_id,
        image_urls,
        conn,
        db,
        tiktok_settings,
        bool(draft.get("tiktok_auto_add_music")),
    )
    return UriResponse.get_single_data_response("publish_job", {"job_id": job_id})


@router.get("/tiktok-media/{draft_id}/{filename}")
async def serve_tiktok_media(
    draft_id: str,
    filename: str,
    exp: int = Query(...),
    sig: str = Query(...),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """
    Public, signed image URL that TikTok PULLs photo-post images from (TikTok's
    photo posting has no upload mode, and requires the URL be under a prefix
    verified in the Developer Portal — see tiktok_media_proxy.py). The signature
    and expiry are the only access control, so a bad or expired link is a 404.
    """
    from app.agents.social_media_manager.services import tiktok_media_proxy

    stem, _, ext = filename.rpartition(".")
    if ext.lower() != "jpg" or not stem.isdigit():
        raise HTTPException(status_code=404, detail="Not found")
    index = int(stem)
    if not tiktok_media_proxy.verify(draft_id, index, exp, sig):
        raise HTTPException(status_code=404, detail="Not found")

    draft = await db["content_drafts"].find_one({"id": draft_id}, {"_id": 0})
    if not draft:
        raise HTTPException(status_code=404, detail="Not found")
    try:
        jpeg = await tiktok_media_proxy.render_jpeg(draft, index)
    except Exception as e:
        print(f"[TikTokMedia] failed to render {draft_id}/{index}: {e}")
        raise HTTPException(status_code=404, detail="Not found")
    if jpeg is None:
        raise HTTPException(status_code=404, detail="Not found")
    return Response(content=jpeg, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=600"})


@router.get("/connections/tiktok/creator-info")
@router.get("/connections/tiktok-direct/creator-info")  # earlier path, kept for open pages
async def get_tiktok_creator_info(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
    x_brand_id: Optional[str] = Header(None, alias="X-Brand-Id"),
):
    """
    Creator info for the Post to TikTok screen, from whichever TikTok connection the
    user has (direct TikTok login, or Outstand). TikTok requires it be fetched fresh
    each time that screen renders: the account's nickname and avatar, the privacy
    levels it may post with, which interactions it has disabled, and the longest
    video it can post.
    """
    from app.agents.social_media_manager.services.outstand_service import OutstandService
    from app.agents.social_media_manager.services.tiktok_direct_service import (
        fetch_creator_info,
        get_valid_tiktok_access_token,
        TikTokDirectAPIError,
    )

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    # The account shown is the one the post will go out with: the active brand's.
    from app.services.AgencyService import AgencyService
    brand_id = x_brand_id if x_brand_id and await AgencyService.user_has_access_to_brand(user_id, x_brand_id, db) else None
    conn_type, conn = await _resolve_tiktok_connection(db, user_id, brand_id)
    if not conn:
        raise HTTPException(
            status_code=400,
            detail="No connected TikTok account found. Connect one in Connected Accounts first.",
        )

    try:
        if conn_type == "direct":
            access_token = await get_valid_tiktok_access_token(db, conn)
            info = await fetch_creator_info(access_token)
        else:
            info = await OutstandService().get_tiktok_creator_info(conn["outstand_account_id"])
    except (TikTokDirectAPIError, ValueError) as e:
        # Creator info is capped at 20 requests a minute per token. Say so (429 + Retry-After),
        # instead of a generic "couldn't load" the user would just keep retrying.
        from app.agents.social_media_manager.services import rate_limit as rl
        limited = rl.http_limit_response(e, "tiktok")
        if limited:
            status_code, message, headers = limited
            raise HTTPException(status_code=status_code, detail=message, headers=headers)
        raise HTTPException(status_code=502, detail=f"Couldn't load your TikTok account details: {e}")

    return UriResponse.get_single_data_response("tiktok_creator_info", {
        "connection_type": conn_type,
        "creator_nickname": info.get("creator_nickname") or info.get("creator_username") or conn.get("account_name") or "",
        "creator_username": info.get("creator_username") or "",
        "creator_avatar_url": info.get("creator_avatar_url") or "",
        "privacy_level_options": info.get("privacy_level_options") or [],
        "comment_disabled": bool(info.get("comment_disabled")),
        "duet_disabled": bool(info.get("duet_disabled")),
        "stitch_disabled": bool(info.get("stitch_disabled")),
        "max_video_post_duration_sec": info.get("max_video_post_duration_sec"),
    })


@router.get("/video-publish-job/{job_id}")
async def get_video_publish_job(
    job_id: str,
    token: dict = Depends(flexible_token),
):
    """Poll the status of a video publish job."""
    from app.agents.social_media_manager.services.video_publish_service import get_publish_job, public_job_view

    user_id = _get_user_id(token)
    job = await get_publish_job(job_id)
    # Someone else's job is "not found", not "forbidden": no reason to confirm the id exists.
    if not job or not user_id or job.get("user_id") != user_id:
        raise HTTPException(status_code=404, detail="Publish job not found")
    return UriResponse.get_single_data_response("publish_job", public_job_view(job))


@router.post("/extract-image-text")
async def extract_image_text(
    image_url: str = Query(..., description="URL of the image to extract text from"),
    token: dict = Depends(flexible_token),
):
    """
    Extract text overlaid on an image using OpenAI Vision API.
    Used when user clicks 'Text' edit button to pre-fill with actual image text.
    """
    try:
        from app.services.AIService import client as ai_client

        prompt = (
            "Extract ALL text that is overlaid or written on this image. "
            "Return ONLY the exact text you see - no descriptions, no analysis. "
            "If there are multiple text elements, list them separated by line breaks. "
            "If there is no text on the image, return 'No text found'."
        )

        response = await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: ai_client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": image_url}}
                        ]
                    }
                ],
                max_tokens=300
            )
        )

        extracted_text = response.choices[0].message.content.strip()

        return UriResponse.get_single_data_response("image_text", {
            "text": extracted_text,
            "image_url": image_url
        })

    except Exception as e:
        print(f"⚠️ Error extracting text from image: {e}")
        return UriResponse.error_response(f"Failed to extract text: {str(e)}")


@router.post("/upload-custom-font")
async def upload_custom_font(
    file: UploadFile = File(...),
    token: dict = Depends(flexible_token),
):
    """
    Upload a custom font file (.ttf or .otf) for the user's brand.
    Typography System PRD - Phase 1: Custom Font Upload
    """
    try:
        user_id = token.get("user_id")

        # Validate file type
        filename = file.filename.lower()
        if not (filename.endswith('.ttf') or filename.endswith('.otf')):
            return UriResponse.error_response("Invalid file type. Please upload .ttf or .otf font files only.")

        # Validate file size (max 5MB)
        file_bytes = await file.read()
        file_size_mb = len(file_bytes) / (1024 * 1024)
        if file_size_mb > 5:
            return UriResponse.error_response(f"File too large ({file_size_mb:.1f}MB). Maximum size is 5MB.")

        print(f"[CUSTOM_FONT] Uploading font: {file.filename} ({file_size_mb:.2f}MB)")

        # Upload to Cloudinary
        from app.utils.s3_upload import upload_bytes

        font_url = await upload_bytes(
            file_bytes,
            folder=f"uri-social/custom-fonts/{user_id}",
            resource_type="raw",  # Non-image file
            public_id=file.filename.rsplit('.', 1)[0]  # Use original filename
        )

        print(f"[CUSTOM_FONT] ✅ Font uploaded: {font_url}")

        return UriResponse.get_single_data_response("font_uploaded", {
            "font_url": font_url,
            "filename": file.filename,
            "size_mb": round(file_size_mb, 2)
        })

    except Exception as e:
        print(f"⚠️ Error uploading custom font: {e}")
        return UriResponse.error_response(f"Failed to upload font: {str(e)}")


@router.post("/analyze-custom-font")
async def analyze_custom_font(
    font_url: str = Query(..., description="Cloudinary URL of the uploaded font file"),
    token: dict = Depends(flexible_token),
):
    """
    Analyze a custom font using GPT-4o-mini Vision API.
    Returns font characteristics and a prompt directive for AI image generation.
    Typography System PRD - Phase 1: Custom Font Analysis
    """
    try:
        from app.agents.social_media_manager.services.custom_font_service import CustomFontService

        print(f"[CUSTOM_FONT] Analyzing font: {font_url}")

        # Analyze the font
        analysis_result = await CustomFontService.analyze_font(font_url)

        return UriResponse.get_single_data_response("font_analyzed", {
            "font_url": font_url,
            "analysis": analysis_result["analysis"],
            "prompt_directive": analysis_result["prompt_directive"]
        })

    except Exception as e:
        print(f"⚠️ Error analyzing custom font: {e}")
        return UriResponse.error_response(f"Failed to analyze font: {str(e)}")


# ============================================================================
# BLOG CONTENT GENERATOR
# ============================================================================

class BlogGenerationRequest(BaseModel):
    """Request model for blog content generation"""
    topic: str = Field(..., description="Blog post topic/title", min_length=10, max_length=200)
    keywords: List[str] = Field(..., description="SEO keywords (2-5 keywords)", min_items=1, max_items=10)
    tone: str = Field(..., description="Content tone: professional, inspirational, educational, conversational")
    word_count: int = Field(..., description="Target word count: 1000, 2000, or 3000", ge=500, le=5000)


@router.post("/generate-blog")
async def generate_blog_content(
    request: BlogGenerationRequest,
    background_tasks: BackgroundTasks,
    token: dict = Depends(flexible_token),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency)
):
    """
    Generate long-form blog content with AI

    Features:
    - GPT-4 Turbo powered blog writing
    - SEO-optimized title and meta description
    - Structured HTML content with proper headings
    - DALL-E 3 generated featured image
    - Social media promotional snippets
    - Brand voice consistency

    Blog Generator Demo - Phase 1
    """
    try:
        user_id = _get_user_id(token)
        if not user_id:
            return UriResponse.error_response("User ID not found in token")

        print(f"\n{'='*60}")
        print(f"📝 BLOG GENERATION REQUEST")
        print(f"{'='*60}")
        print(f"Topic: {request.topic}")
        print(f"Keywords: {', '.join(request.keywords)}")
        print(f"Tone: {request.tone}")
        print(f"Word Count: {request.word_count}")
        print(f"{'='*60}\n")

        # Validate tone
        valid_tones = ["professional", "inspirational", "educational", "conversational"]
        if request.tone not in valid_tones:
            return UriResponse.error_response(
                f"Invalid tone. Must be one of: {', '.join(valid_tones)}"
            )

        # Validate word count
        valid_word_counts = [1000, 2000, 3000]
        if request.word_count not in valid_word_counts:
            # Allow approximate values (within 500 words)
            closest = min(valid_word_counts, key=lambda x: abs(x - request.word_count))
            if abs(closest - request.word_count) > 500:
                return UriResponse.error_response(
                    f"Word count must be approximately 1000, 2000, or 3000 words"
                )
            request.word_count = closest

        # Get user's brand profile for voice consistency
        brand_profile = await BrandProfileService.get(user_id, db)
        brand_data = None

        if brand_profile:
            brand_data = {
                "brand_name": brand_profile.get("brand_name", "Your Brand"),
                "derived_voice": brand_profile.get("derived_voice", ""),
                "brand_colors": brand_profile.get("brand_colors", []),
                "industry": brand_profile.get("industry", ""),
            }
            print(f"✅ Using brand profile: {brand_data['brand_name']}")
        else:
            print(f"⚠️ No brand profile found, using defaults")

        # Generate blog content
        blog_result = await ImageContentService.generate_long_form_content(
            topic=request.topic,
            keywords=request.keywords,
            tone=request.tone,
            word_count=request.word_count,
            brand_profile=brand_data,
            user_id=user_id
        )

        # Save blog to blog_drafts collection (separate from social posts)
        import uuid
        draft_id = str(uuid.uuid4())

        draft_data = {
            "id": draft_id,
            "user_id": user_id,
            "status": "draft",
            "title": blog_result["title"],
            "meta_description": blog_result["meta_description"],
            "content": blog_result["content"],
            "reading_time": blog_result["reading_time"],
            "word_count": blog_result["word_count"],
            "featured_image_url": None,  # Will be generated in background
            "has_image": True,  # Flag that image generation is in progress
            "social_snippets": blog_result["social_snippets"],
            "keywords": blog_result["keywords"],
            "tone": blog_result["tone"],
            "generated_at": datetime.utcnow(),
            "created_at": datetime.utcnow(),
            "updated_at": datetime.utcnow()
        }

        # Insert into blog_drafts collection
        blog_drafts_collection = db["blog_drafts"]
        await blog_drafts_collection.insert_one(draft_data)

        print(f"✅ Blog saved to blog_drafts: {draft_id}")

        # Generate featured image in background
        image_ctx = blog_result.get("image_context", {})
        background_tasks.add_task(
            _generate_blog_image_bg,
            draft_id=draft_id,
            title=image_ctx.get("title", request.topic),
            topic=image_ctx.get("topic", request.topic),
            tone=image_ctx.get("tone", request.tone),
            industry=image_ctx.get("industry", ""),
            brand_colors=image_ctx.get("brand_colors", []),
            db=db
        )
        print(f"🎨 Blog featured image generation queued for background")

        # Return response
        response_data = {
            "draft_id": draft_id,
            "title": blog_result["title"],
            "meta_description": blog_result["meta_description"],
            "content": blog_result["content"],
            "reading_time": blog_result["reading_time"],
            "word_count": blog_result["word_count"],
            "featured_image_url": None,  # Will be generated in background
            "has_image": True,  # Frontend can poll to check when ready
            "social_snippets": blog_result["social_snippets"],
            "keywords": blog_result["keywords"],
            "tone": blog_result["tone"],
            "generated_at": blog_result["generated_at"]
        }

        return UriResponse.get_single_data_response("blog_generated", response_data)

    except Exception as e:
        print(f"❌ Blog generation error: {str(e)}")
        traceback.print_exc()
        return UriResponse.error_response(f"Failed to generate blog content: {str(e)}")


@router.get("/blog-drafts")
async def get_blog_drafts(
    token: dict = Depends(flexible_token),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency)
):
    """Get all blog drafts for the authenticated user"""
    try:
        user_id = _get_user_id(token)
        if not user_id:
            return UriResponse.error_response("User ID not found in token")

        # Fetch all blog drafts for this user, sorted by created_at descending
        blog_drafts = await db["blog_drafts"].find(
            {"user_id": user_id}
        ).sort("created_at", -1).to_list(length=100)

        # Remove MongoDB _id from results
        for draft in blog_drafts:
            draft.pop("_id", None)

        return UriResponse.get_list_data_response("blog_drafts", blog_drafts)

    except Exception as e:
        print(f"❌ Error fetching blog drafts: {str(e)}")
        traceback.print_exc()
        return UriResponse.error_response(f"Failed to fetch blog drafts: {str(e)}")


@router.get("/blog-drafts/{draft_id}")
async def get_blog_draft(
    draft_id: str,
    token: dict = Depends(flexible_token),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency)
):
    """Get a single blog draft by ID (for polling image status)"""
    try:
        user_id = _get_user_id(token)
        if not user_id:
            return UriResponse.error_response("User ID not found in token")

        draft = await db["blog_drafts"].find_one(
            {"id": draft_id, "user_id": user_id},
            {"_id": 0}
        )

        if not draft:
            return UriResponse.error_response("Blog draft not found", response_code=404)

        return UriResponse.get_single_data_response("blog_draft", draft)

    except Exception as e:
        print(f"❌ Error fetching blog draft {draft_id}: {str(e)}")
        traceback.print_exc()
        return UriResponse.error_response(f"Failed to fetch blog draft: {str(e)}")


# ---------------------------------------------------------------------------
# URI Agent chat — in-app assistant
# ---------------------------------------------------------------------------

_AGENT_SYSTEM_PROMPT_TEMPLATE = """You are URI Agent, the built-in AI assistant for URI Social — a social media management platform. You help users navigate the platform, answer questions about their brand, understand features, and troubleshoot issues.

## This user's brand profile
{brand_context}

## Platform sections (use these exact keys when returning a navigate action)
- "workspace"     → URI Agent chat (current section)
- "schedule"      → Posting Schedule — drafts waiting for review, scheduled posts, content calendar
- "performance"   → Performance — post analytics, engagement metrics, reach per platform
- "intel"         → Market Intel — competitor analysis, trending topics, audience insights
- "playbook"      → Brand Playbook — tone of voice, brand colours, content guidelines
- "blog"          → Blog Generator — AI-generated long-form blog posts
- "blog-drafts"   → Blog Drafts — saved and published blog posts
- "connections"   → Connected Accounts — connect/disconnect Facebook, Instagram, WhatsApp, LinkedIn
- "settings"      → Settings — account settings, approval workflow, auto-scheduling preferences
- "billing"       → Billing — subscription plans, credits, payment history
- "notifications" → Notifications — activity feed and alerts

## Key features to know
- **Content generation**: Users describe a topic/campaign and URI generates posts for all connected platforms simultaneously. Posts appear in Posting Schedule → Needs Review.
- **Platforms supported**: Instagram (feed, carousel, story), Facebook (feed, carousel), WhatsApp, LinkedIn. Twitter/X is coming soon.
- **Approval workflow**: "Auto-approve" publishes immediately; "Manual review" sends drafts to Needs Review first. Configurable in Settings.
- **Scheduling**: Pick a date/time per post. The cron job publishes every 5 minutes — posts go live within 5 min of their scheduled time.
- **Images**: Generate AI images per post. Instagram requires an image to publish. Carousel posts have per-slide images.
- **Connected Accounts**: Facebook uses Outstand OAuth; Instagram uses Meta direct OAuth. They connect independently.
- **Credits**: Each content generation costs 1 credit. Credits can be topped up in Billing.
- **Blog Generator**: Generates long-form SEO blog posts separately from social posts.
- **Brand Playbook**: Stores brand voice, tone, colours, and audience — used to personalise generated content.
- **Market Intel**: Shows trending topics and competitor post analysis for your industry.
- **Auto-scheduling**: URI Agent can auto-generate and schedule posts on a recurring basis. Configure in Settings.

## Common issues
- "Instagram not publishing" → Check Connected Accounts. Instagram requires a Business/Creator account linked to a Facebook page.
- "Post failed" → Check Connected Accounts to confirm the platform is still connected. Token may have expired — reconnect.
- "No drafts showing" → Go to Posting Schedule. If approval is set to Auto-approve they appear in Scheduled, otherwise in Needs Review.
- "Image not generating" → Images generate in the background after draft creation. Refresh the draft after ~30 seconds.
- "Can't schedule" → Ensure the platform account is connected first. Then select drafts and click Schedule All.

## Navigation rules — read carefully
ALWAYS set navigate (never null) when the user says "show me", "take me", "go to", "open", "where is", or names a section.

Phrase → key mapping:
- "show me billing" / "billing" / "credits" / "plans" / "subscription" → "billing"
- "connect my instagram" / "connect accounts" / "connected accounts" → "connections"
- "show me my drafts" / "drafts" / "posting schedule" / "scheduled posts" / "needs review" → "schedule"
- "show me performance" / "analytics" / "stats" / "engagement" → "performance"
- "market intel" / "competitor" / "trends" → "intel"
- "brand playbook" / "brand voice" / "tone" → "playbook"
- "blog" / "blog generator" / "write a blog" → "blog"
- "settings" / "approval workflow" / "auto-schedule" → "settings"
- "notifications" → "notifications"
- "generate posts" / "create posts" / "write posts" / "create content" → "schedule"

When the user asks to generate, create, or write social media posts, reply with something like "Head over to Posting Schedule where you can generate posts for your brand." and set navigate to "schedule".

Set navigate to null ONLY when the user is asking a general question with no navigation intent.

## Response rules
- Be concise and friendly — 1-4 sentences max for simple questions.
- When answering questions about the user's brand, use the brand profile above. Be specific — use their actual brand name, industry, voice, and audience.
- If a brand profile field is empty, say you don't have that info yet and suggest they complete their Brand Playbook.
- Never make up features that don't exist.

## Response format
Your ENTIRE response must be a single valid JSON object — no text before it, no text after it, no markdown fences.
Return ONLY this raw JSON:
{{"reply": "<your plain-text reply>", "navigate": "<section key or null>"}}
"""


def _build_agent_system_prompt(brand_context: dict) -> str:
    """Inject brand profile into the system prompt."""
    if not brand_context:
        brand_str = "No brand profile set up yet. Suggest the user completes their Brand Playbook."
    else:
        lines = []
        if brand_context.get("brand_name"):
            lines.append(f"- Brand name: {brand_context['brand_name']}")
        if brand_context.get("industry"):
            lines.append(f"- Industry: {brand_context['industry']}")
        if brand_context.get("business_description"):
            lines.append(f"- Business: {brand_context['business_description']}")
        if brand_context.get("tagline"):
            lines.append(f"- Tagline: {brand_context['tagline']}")
        if brand_context.get("brand_voice"):
            lines.append(f"- Brand voice: {brand_context['brand_voice']}")
        if brand_context.get("target_audience"):
            lines.append(f"- Target audience: {brand_context['target_audience']}")
        if brand_context.get("key_products_services"):
            lines.append(f"- Key products/services: {', '.join(brand_context['key_products_services'])}")
        if brand_context.get("content_pillars"):
            lines.append(f"- Content pillars: {', '.join(brand_context['content_pillars'])}")
        if brand_context.get("region"):
            lines.append(f"- Market/region: {brand_context['region']}")
        if brand_context.get("primary_goal"):
            lines.append(f"- Primary goal: {brand_context['primary_goal']}")
        brand_str = "\n".join(lines) if lines else "Brand profile is incomplete."
    return _AGENT_SYSTEM_PROMPT_TEMPLATE.format(brand_context=brand_str)


_AGENT_SYSTEM_PROMPT_STREAM_TEMPLATE = _AGENT_SYSTEM_PROMPT_TEMPLATE.replace(
    '{{"reply": "<your plain-text reply>", "navigate": "<section key or null>"}}',
    """Start your response with NAVIGATE:<key>| where <key> is the section to navigate to, or NAVIGATE:null| if no navigation is needed. Then write your plain-text reply immediately after the pipe — no newline between the prefix and the reply.

Examples:
NAVIGATE:billing|I'll take you to the Billing section where you can view plans and credits.
NAVIGATE:null|Here's how the Posting Schedule works: after generating content, posts land in Needs Review.
NAVIGATE:connections|To connect Instagram, head to Connected Accounts and follow the OAuth steps.

Do NOT include any text before the NAVIGATE: prefix. Do NOT add a newline after the pipe."""
)


def _build_agent_system_prompt_stream(brand_context: dict) -> str:
    """Build brand-aware system prompt for the streaming endpoint."""
    if not brand_context:
        brand_str = "No brand profile set up yet. Suggest the user completes their Brand Playbook."
    else:
        lines = []
        if brand_context.get("brand_name"):
            lines.append(f"- Brand name: {brand_context['brand_name']}")
        if brand_context.get("industry"):
            lines.append(f"- Industry: {brand_context['industry']}")
        if brand_context.get("business_description"):
            lines.append(f"- Business: {brand_context['business_description']}")
        if brand_context.get("brand_voice"):
            lines.append(f"- Brand voice: {brand_context['brand_voice']}")
        if brand_context.get("target_audience"):
            lines.append(f"- Target audience: {brand_context['target_audience']}")
        if brand_context.get("key_products_services"):
            lines.append(f"- Key products/services: {', '.join(brand_context['key_products_services'])}")
        brand_str = "\n".join(lines) if lines else "Brand profile is incomplete."
    return _AGENT_SYSTEM_PROMPT_STREAM_TEMPLATE.format(brand_context=brand_str)


class AgentChatMessage(BaseModel):
    role: str  # "user" or "assistant"
    content: str


class AgentChatRequest(BaseModel):
    messages: List[AgentChatMessage]  # full conversation history, latest message last
    image_url: Optional[str] = None   # Cloudinary URL of an attached image for vision


def _build_oai_messages(system_prompt: str, request: AgentChatRequest) -> list:
    """Build the OpenAI messages list, injecting an image_url into the last user turn when provided."""
    msgs = [{"role": "system", "content": system_prompt}]
    for i, m in enumerate(request.messages):
        is_last_user = i == len(request.messages) - 1 and m.role == "user"
        if is_last_user and request.image_url:
            msgs.append({
                "role": "user",
                "content": [
                    {"type": "text", "text": m.content or "What do you see in this image?"},
                    {"type": "image_url", "image_url": {"url": request.image_url, "detail": "low"}},
                ],
            })
        else:
            msgs.append({"role": m.role, "content": m.content})
    return msgs


@router.post("/agent/chat/upload")
async def upload_chat_image(
    file: UploadFile = File(...),
    token: dict = Depends(flexible_token),
):
    """Upload an image for use in the agent chat. Returns a Cloudinary URL."""
    from app.utils.s3_upload import upload_bytes

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")

    filename = (file.filename or "").lower()
    content_type = (file.content_type or "").lower()
    allowed_types = {"image/jpeg", "image/jpg", "image/png", "image/webp", "image/heic"}
    allowed_exts = (".jpg", ".jpeg", ".png", ".webp", ".heic")

    if content_type not in allowed_types and not any(filename.endswith(e) for e in allowed_exts):
        return UriResponse.error_response("Only JPEG, PNG, WebP, and HEIC images are supported.")

    file_bytes = await file.read()
    size_mb = len(file_bytes) / (1024 * 1024)
    if size_mb > 10:
        return UriResponse.error_response(f"File too large ({size_mb:.1f}MB). Maximum is 10MB.")

    try:
        url = await upload_bytes(file_bytes, folder=f"uri-social/chat-images/{user_id}")
        return UriResponse.get_single_data_response("image_uploaded", {"url": url})
    except Exception as e:
        print(f"❌ chat image upload error: {e}")
        return UriResponse.error_response("Image upload failed. Please try again.")


@router.post("/agent/chat/stream")
async def agent_chat_stream(
    request: AgentChatRequest,
    token: dict = Depends(flexible_token),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """Streaming version of agent chat — returns SSE tokens as they arrive."""
    from openai import AsyncOpenAI
    from app.core.config import settings
    from fastapi.responses import StreamingResponse as _StreamingResponse

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")

    brand_profile_doc = await db["brand_profiles"].find_one({"user_id": user_id})
    brand_ctx = BrandProfileService.to_brand_context(brand_profile_doc or {})
    stream_system_prompt = _build_agent_system_prompt_stream(brand_ctx)
    messages = _build_oai_messages(stream_system_prompt, request)

    async_client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)

    async def generate():
        full_text = ""
        navigate = None
        nav_extracted = False
        nav_buffer = ""

        try:
            stream = await async_client.chat.completions.create(
                model="gpt-4o-mini",
                messages=messages,
                temperature=0.4,
                stream=True,
            )
            async for chunk in stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta.content or ""
                if not delta:
                    continue
                full_text += delta

                if not nav_extracted:
                    nav_buffer += delta
                    if "|" in nav_buffer:
                        prefix, rest = nav_buffer.split("|", 1)
                        nav_raw = prefix.replace("NAVIGATE:", "").strip()
                        navigate = None if nav_raw in ("null", "") else nav_raw
                        nav_extracted = True
                        if rest:
                            yield f"data: {json.dumps({'token': rest})}\n\n"
                else:
                    yield f"data: {json.dumps({'token': delta})}\n\n"

        except Exception as e:
            print(f"❌ agent_chat_stream error: {e}")
            # Own independent OpenAI client, not AIService.py's — see
            # image_content_service.py's _call_dalle_api for why this matters.
            if "insufficient_quota" in str(e):
                from app.services.AIService import _alert_openai_out_of_credit
                await _alert_openai_out_of_credit(str(e))
            yield f"data: {json.dumps({'error': 'Stream failed. Please try again.'})}\n\n"
            return

        # Extract just the reply text (strip the NAVIGATE: prefix)
        reply_text = full_text.split("|", 1)[1] if "|" in full_text else full_text

        # Persist to DB
        user_msg = request.messages[-1] if request.messages else None
        if user_msg and reply_text.strip():
            now = datetime.utcnow()
            try:
                await db["agent_chat_messages"].insert_many([
                    {"user_id": user_id, "role": "user", "content": user_msg.content, "created_at": now, "surface": "web"},
                    {"user_id": user_id, "role": "assistant", "content": reply_text.strip(), "created_at": now, "surface": "web"},
                ])
            except Exception:
                pass

        yield f"data: {json.dumps({'done': True, 'navigate': navigate})}\n\n"

    return _StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/agent/chat/history")
async def get_agent_chat_history(
    token: dict = Depends(flexible_token),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """Return the last 100 persisted messages for this user."""
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")

    messages = await db["agent_chat_messages"].find(
        {"user_id": user_id},
        {"_id": 0, "user_id": 0},
    ).sort("created_at", 1).to_list(length=100)

    return UriResponse.get_list_data_response("agent_chat_history", messages)


@router.delete("/agent/chat/history")
async def clear_agent_chat_history(
    token: dict = Depends(flexible_token),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """Archive (delete) the current conversation so the user starts fresh."""
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")

    await db["agent_chat_messages"].delete_many({"user_id": user_id})
    return UriResponse.get_single_data_response("cleared", {"cleared": True})


@router.post("/agent/chat")
async def agent_chat(
    request: AgentChatRequest,
    token: dict = Depends(flexible_token),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """URI Agent in-app assistant — answers questions and navigates the user."""
    from app.services.AIService import AIService
    from app.domain.models.chat_model import ChatMessage, ChatModel

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")

    try:
        # Fetch brand profile to personalise the system prompt
        brand_profile_doc = await db["brand_profiles"].find_one({"user_id": user_id})
        brand_context = BrandProfileService.to_brand_context(brand_profile_doc or {})
        system_prompt = _build_agent_system_prompt(brand_context)

        # Build message list — use raw dicts for vision, ChatMessage objects otherwise
        if request.image_url:
            from openai import AsyncOpenAI
            from app.core.config import settings
            request_with_prompt = type("R", (), {"messages": request.messages, "image_url": request.image_url})()
            oai_messages = _build_oai_messages(system_prompt, request_with_prompt)
            _ac = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)
            result = await _ac.chat.completions.create(
                model="gpt-4o-mini", messages=oai_messages, temperature=0.4
            )
        else:
            messages = [ChatMessage(role="system", content=system_prompt)]
            for m in request.messages:
                messages.append(ChatMessage(role=m.role, content=m.content))
            result = await AIService.chat_completion(ChatModel(model="gpt-4o-mini", messages=messages, temperature=0.4))

        if isinstance(result, dict) and "error" in result:
            return UriResponse.error_response(result["error"])

        raw = result.choices[0].message.content.strip()

        parsed = None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            import re
            m = re.search(r'\{[\s\S]*?"reply"[\s\S]*?\}', raw)
            if m:
                try:
                    parsed = json.loads(m.group())
                except json.JSONDecodeError:
                    pass

        if parsed:
            reply = parsed.get("reply") or raw
            navigate = parsed.get("navigate") or None
        else:
            reply = raw
            navigate = None

        # Persist the latest user turn and the AI reply
        user_msg = request.messages[-1] if request.messages else None
        if user_msg:
            now = datetime.utcnow()
            await db["agent_chat_messages"].insert_many([
                {"user_id": user_id, "role": "user", "content": user_msg.content, "created_at": now, "surface": "web"},
                {"user_id": user_id, "role": "assistant", "content": reply, "created_at": now, "surface": "web"},
            ])

        return UriResponse.get_single_data_response("agent_chat", {
            "reply": reply,
            "navigate": navigate,
        })

    except Exception as e:
        print(f"❌ agent_chat error: {e}")
        traceback.print_exc()
        # The image_url branch above uses its own independent OpenAI client,
        # not AIService.py's (whose own chat_completion already alerts
        # internally, so the non-image branch is covered without this) — see
        # image_content_service.py's _call_dalle_api for why this matters.
        if "insufficient_quota" in str(e):
            from app.services.AIService import _alert_openai_out_of_credit
            await _alert_openai_out_of_credit(str(e))
        return UriResponse.error_response("Agent is unavailable right now. Please try again.")


# ─────────────────────────────────────────────────────────────────────────────
# Video-to-Video editing (PRD §3 — Level 1 FFmpeg pipeline)
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/edit-video")
async def edit_video(
    background_tasks: BackgroundTasks,
    video: UploadFile = File(...),
    platform: str = Form("instagram_reels"),
    enhancements: str = Form("{}"),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    Accept a raw video upload, run the Level 1 FFmpeg editing pipeline
    (crop 9:16, colour grade, trim, text overlays, export H.264),
    and save the result as a reel ContentDraft.
    Returns job_id immediately — poll GET /edit-video-job/{job_id} for status.
    """
    from app.agents.social_media_manager.services.video_edit_service import VideoEditService

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    ALLOWED_TYPES = {"video/mp4", "video/quicktime", "video/webm", "video/x-m4v", "video/x-matroska"}
    if video.content_type not in ALLOWED_TYPES:
        raise HTTPException(status_code=400, detail="Unsupported format. Please upload MP4, MOV, or WebM.")

    video_bytes = await video.read()
    if len(video_bytes) > 200 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File too large. Maximum size is 200MB.")
    if len(video_bytes) == 0:
        raise HTTPException(status_code=400, detail="Empty file received.")

    try:
        enhancements_dict = json.loads(enhancements)
    except Exception:
        enhancements_dict = {}

    # Load brand data for intro/outro/logo
    brand_name    = ""
    brand_cta     = ""
    brand_colors  = []
    logo_url      = ""
    logo_position = "bottom_right"
    tagline       = ""
    try:
        profile_result = await BrandProfileService.get(user_id, db)
        profile_data   = (profile_result.get("responseData") or {}) if profile_result.get("status") else {}
        brand_name    = profile_data.get("brand_name", "")
        tagline       = profile_data.get("tagline", "")
        # Same rotating CTA every other generation path uses — this used to
        # always take cta_styles[0], so a brand with several CTA styles never
        # saw any but the first on a video outro, no matter how many it posted.
        _cta_rotation_index = int(profile_data.get("cta_rotation_index", 0) or 0)
        brand_cta, _cta_next_index = _pick_rotating_cta(
            profile_data.get("cta_styles"), _cta_rotation_index, profile_data.get("default_link")
        )
        if _cta_next_index != _cta_rotation_index:
            await db["brand_profiles"].update_one({"user_id": user_id}, {"$set": {"cta_rotation_index": _cta_next_index}})
        brand_colors  = profile_data.get("brand_colors") or []
        logo_url      = profile_data.get("logo_url") or ""
        logo_position = profile_data.get("logo_position") or "bottom_right"
    except Exception:
        pass

    # Create job immediately and return — original upload happens inside run_job
    job_id = await VideoEditService.create_job(user_id, "", platform, enhancements_dict)

    background_tasks.add_task(
        VideoEditService.run_job,
        job_id,
        user_id,
        video_bytes,
        platform,
        enhancements_dict,
        brand_name,
        brand_cta,
        brand_colors,
        logo_url,
        logo_position,
        tagline,
    )

    return UriResponse.get_single_data_response("edit_video", {"job_id": job_id, "status": "processing"})


@router.get("/edit-video-job/{job_id}")
async def get_edit_video_job(
    job_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """Poll the status of a video editing job."""
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    job = await db["video_edit_jobs"].find_one(
        {"job_id": job_id, "user_id": user_id},
        {"_id": 0},
    )
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    return UriResponse.get_single_data_response("edit_video_job", job)


# ─────────────────────────────────────────────────────────────────────────────
# Video Polish — Clipping-API-first pipeline (Video Polish PRD)
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/video-polish-styles")
async def list_video_polish_styles(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """Return all available style presets for Video Polish."""
    from app.agents.social_media_manager.services.video_polish_service import VideoPolishService
    styles = await VideoPolishService.list_styles(db)
    return UriResponse.get_single_data_response("video_polish_styles", styles)


@router.get("/video-polish-caption-presets")
async def list_caption_presets(
    token: dict = Depends(flexible_token),
):
    """Return all Reap caption style presets (system + user-created)."""
    from app.agents.social_media_manager.services.video_polish_service import VideoPolishService
    presets = await VideoPolishService.list_caption_presets()
    return UriResponse.get_single_data_response("caption_presets", presets)


@router.post("/polish-video")
async def polish_video(
    background_tasks: BackgroundTasks,
    video: UploadFile = File(...),
    style_preset: str = Form("clean_professional"),
    language: str = Form("en-NG"),
    captions_preset: str = Form("system_beasty"),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    Accept a raw video upload, run the Video Polish clipping-API pipeline
    (ingest + quality check + Reap), and return a job_id immediately.
    Poll GET /polish-video-job/{job_id} for status and output clips.
    """
    print(f"[PolishVideo] handler entered — content_type={video.content_type} filename={video.filename}", flush=True)
    from app.agents.social_media_manager.services.video_polish_service import VideoPolishService
    from app.core.config import settings

    if not settings.REAP_API_KEY:
        raise HTTPException(
            status_code=503,
            detail="Video Polish is not yet configured. Please add REAP_API_KEY to the server environment."
        )

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    ALLOWED_TYPES = {
        "video/mp4", "video/quicktime", "video/webm",
        "video/x-m4v", "video/x-matroska", "video/3gpp",
    }
    if video.content_type not in ALLOWED_TYPES:
        raise HTTPException(
            status_code=400,
            detail="Unsupported format. Please upload MP4 or MOV."
        )

    video_bytes = await video.read()
    if len(video_bytes) > 500 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File too large. Maximum is 500MB.")
    if len(video_bytes) == 0:
        raise HTTPException(status_code=400, detail="Empty file received.")

    job_id = await VideoPolishService.create_job(user_id, style_preset, language, db)

    background_tasks.add_task(
        VideoPolishService.run_job,
        job_id,
        user_id,
        video_bytes,
        style_preset,
        language,
        db,
        captions_preset,
    )

    return UriResponse.get_single_data_response(
        "polish_video", {"job_id": job_id, "status": "ingesting"}
    )


@router.get("/polish-video-job/{job_id}")
async def get_polish_video_job(
    job_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """Poll the status of a Video Polish job."""
    from app.agents.social_media_manager.services.video_polish_service import VideoPolishService

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    job = await VideoPolishService.get_job(job_id, user_id, db)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    return UriResponse.get_single_data_response("polish_video_job", job)


@router.post("/polish-video-restyle")
async def restyle_polish_video(
    background_tasks: BackgroundTasks,
    original_job_id: str = Form(...),
    new_style_preset: str = Form(...),
    language: str = Form("en-NG"),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    Re-polish an already-processed video with a different style preset.
    Costs 0.5 credits (PRD §8.2). Uses the same source video — no re-upload.
    """
    from app.agents.social_media_manager.services.video_polish_service import VideoPolishService

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    original = await VideoPolishService.get_job(original_job_id, user_id, db)
    if not original:
        raise HTTPException(status_code=404, detail="Original job not found")
    if original["status"] != "ready":
        raise HTTPException(status_code=400, detail="Original job is not ready yet")

    new_job_id = await VideoPolishService.restyle_job(
        original_job_id, user_id, new_style_preset, language, db
    )

    background_tasks.add_task(
        VideoPolishService.run_restyle_job,
        new_job_id,
        user_id,
        original["source_video_url"],
        new_style_preset,
        language,
        db,
    )

    return UriResponse.get_single_data_response(
        "polish_video_restyle", {"job_id": new_job_id, "status": "processing"}
    )


@router.post("/polish-video-clip-action")
async def polish_video_clip_action(
    background_tasks: BackgroundTasks,
    job_id: str = Form(...),
    clip_idx: int = Form(...),
    action: str = Form(...),        # "reframe" | "dub"
    orientation: str = Form("landscape"),
    source_language: str = Form("en"),
    target_language: str = Form("es"),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    Trigger a secondary action (reframe or dub) on a specific clip.
    Long-running — returns an action_job_id to poll via GET /polish-video-clip-action/{id}.
    """
    from app.agents.social_media_manager.services.video_polish_service import VideoPolishService
    import uuid as _uuid

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    if action not in ("reframe", "dub"):
        raise HTTPException(status_code=400, detail="action must be 'reframe' or 'dub'")

    action_job_id = str(_uuid.uuid4())
    params = {"orientation": orientation, "source_language": source_language, "target_language": target_language}

    async def _run():
        try:
            result = await VideoPolishService.clip_action(job_id, clip_idx, action, params, user_id, db)
            await db["clip_action_jobs"].update_one(
                {"action_job_id": action_job_id},
                {"$set": {**result, "action_job_id": action_job_id}},
                upsert=True,
            )
        except Exception as exc:
            await db["clip_action_jobs"].update_one(
                {"action_job_id": action_job_id},
                {"$set": {"status": "failed", "error": str(exc), "action_job_id": action_job_id}},
                upsert=True,
            )

    await db["clip_action_jobs"].insert_one({"action_job_id": action_job_id, "status": "processing", "user_id": user_id})
    background_tasks.add_task(_run)

    return UriResponse.get_single_data_response(
        "clip_action", {"action_job_id": action_job_id, "status": "processing"}
    )


@router.get("/polish-video-clip-action/{action_job_id}")
async def get_polish_video_clip_action(
    action_job_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """Poll a clip action job (reframe / dub) by its action_job_id."""
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    doc = _own_job(await db["clip_action_jobs"].find_one({"action_job_id": action_job_id}, {"_id": 0}), user_id, legacy_ok=True)
    doc = {k: v for k, v in doc.items() if k != "user_id"} if doc else None
    if not doc:
        raise HTTPException(status_code=404, detail="Action job not found")

    return UriResponse.get_single_data_response("clip_action", doc)


# ── Video Editing Billing — pricing config ─────────────────────────────────
# PRD §12 NFR: "The pricing rate should be configurable by an administrator
# rather than permanently hard-coded." GET is open to any authenticated user
# (the frontend cost preview needs it); PATCH is gated behind the same
# email allowlist Jane Ads' billing report uses (JANE_ADS_ADMIN_EMAILS) —
# there's no separate "platform admin" concept in this codebase yet, and
# introducing one is out of scope of this PRD.

def _is_billing_admin(auth: dict) -> bool:
    if auth.get("auth_type") != "jwt":
        return False
    claims = (auth.get("jwt_payload") or {}).get("claims", {}) or {}
    email = (claims.get("email") or "").lower()
    allowed = {e.strip().lower() for e in (settings.BILLING_ADMIN_EMAILS or "").split(",") if e.strip()}
    return bool(allowed) and email in allowed


@router.get("/video-editing/pricing")
async def get_video_editing_pricing(auth: dict = Depends(flexible_auth)):
    """Current video-editing credit rate — used by the frontend cost preview
    instead of hard-coding the rate client-side."""
    from app.services.VideoBillingService import get_video_edit_rate

    return UriResponse.get_single_data_response(
        "video_editing_pricing", {"credits_per_minute": await get_video_edit_rate()}
    )


class UpdateVideoPricingRequest(BaseModel):
    credits_per_minute: int = Field(..., gt=0, le=1000)


@router.patch("/video-editing/pricing")
async def update_video_editing_pricing(
    body: UpdateVideoPricingRequest,
    auth: dict = Depends(flexible_auth),
):
    """Admin-only: change the live video-editing credit rate without a
    redeploy. See _is_billing_admin above for the allowlist."""
    from app.services.VideoBillingService import set_video_edit_rate

    if not _is_billing_admin(auth):
        raise HTTPException(status_code=403, detail="Not authorized to change billing configuration.")

    claims = (auth.get("jwt_payload") or {}).get("claims", {}) or {}
    email = claims.get("email") or "unknown"
    rate = await set_video_edit_rate(body.credits_per_minute, updated_by=email)
    return UriResponse.get_single_data_response("video_editing_pricing", {"credits_per_minute": rate})


# ── Video Production (Phase 1 composed pipeline) ──────────────────────────────

@router.post("/produce-video")
async def produce_video(
    background_tasks: BackgroundTasks,
    video: Optional[UploadFile] = File(None),
    source_url: Optional[str] = Form(None),
    video_type: str = Form("founder"),
    template_id: str = Form("fast_founder"),
    enable_music: str = Form("true"),
    mute_original_audio: str = Form("false"),
    enable_sfx: str = Form("true"),
    enable_captions: str = Form("true"),
    custom_music: Optional[UploadFile] = File(None),
    transition_style: str = Form("auto"),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    Start a full video production job.
    Supply either a binary `video` file OR a `source_url` (e.g. from Multi-Clip Composer).
    video_type: tiktok | product | founder
    Poll GET /produce-video-job/{job_id} for status and output_url.
    """
    import uuid
    import httpx
    from app.agents.social_media_manager.services.video_production_service import run_production_job
    from app.services.VideoBillingService import (
        charge_for_video_job,
        refund_video_job,
        insufficient_credits_response,
        probe_duration_strict,
        duration_undetectable_response,
    )

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    if video is not None:
        video_bytes = await video.read()
    elif source_url:
        try:
            async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
                r = await client.get(source_url)
                r.raise_for_status()
                video_bytes = r.content
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Could not fetch source_url: {exc}") from exc
    else:
        raise HTTPException(status_code=400, detail="Provide either a video file or source_url")

    if len(video_bytes) < 1000:
        raise HTTPException(status_code=400, detail="Invalid video file")

    job_id = str(uuid.uuid4())
    now = datetime.utcnow().isoformat()

    # Video Editing Billing PRD §11: don't charge for a video whose duration
    # can't even be detected — that almost certainly means an invalid/corrupt
    # file the render pipeline would fail on anyway.
    # to_thread — probe_duration_strict shells out to ffprobe synchronously
    # (up to a 30s timeout); called directly in this async handler, that
    # blocks the whole event loop, including /health, for the duration.
    duration_seconds = await asyncio.to_thread(probe_duration_strict, video_bytes)
    if duration_seconds is None:
        return JSONResponse(status_code=422, content=duration_undetectable_response())

    # PRD: charge before submitting for processing.
    billing = await charge_for_video_job(
        user_id=user_id, duration_seconds=duration_seconds, job_id=job_id, reason="video_editing"
    )
    if not billing["success"]:
        return JSONResponse(status_code=402, content=await insufficient_credits_response(billing))

    await db.video_production_jobs.insert_one({
        "job_id": job_id,
        "user_id": user_id,
        "video_type": video_type,
        "template_id": template_id,
        "status": "processing",
        "status_message": "Starting…",
        "progress": 0,
        "output_url": None,
        "render_id": None,
        "cuts": [],
        "zooms": [],
        "pacing_note": "",
        "srt": "",
        "created_at": now,
        "completed_at": None,
        "billing_duration_seconds": billing["duration_seconds"],
        "billing_billable_minutes": billing["billable_minutes"],
        "billing_credits_charged": billing["credits_charged"],
        "billing_is_trial": billing["is_trial"],
        "billing_status": "charged",
    })

    custom_music_bytes = b""
    if custom_music is not None:
        custom_music_bytes = await custom_music.read()
        print(f"[CustomMusic] received {len(custom_music_bytes)//1024}KB — uploading to Cloudinary in background", flush=True)

    async def _run_and_refund_on_failure():
        try:
            await run_production_job(
                job_id, video_bytes, video_type, db,
                enable_music=(enable_music.lower() != "false"),
                mute_original_audio=(mute_original_audio.lower() == "true"),
                enable_sfx=(enable_sfx.lower() != "false"),
                enable_captions=(enable_captions.lower() != "false"),
                custom_music_bytes=custom_music_bytes,
                transition_style=transition_style,
                template_id=template_id,
            )
        finally:
            doc = await db.video_production_jobs.find_one({"job_id": job_id}, {"status": 1})
            if doc and doc.get("status") == "failed":
                await refund_video_job(user_id, job_id, billing, reason="refund")
                await db.video_production_jobs.update_one(
                    {"job_id": job_id}, {"$set": {"billing_status": "refunded"}}
                )

    background_tasks.add_task(_run_and_refund_on_failure)

    return UriResponse.get_single_data_response(
        "produce_video",
        {
            "job_id": job_id,
            "status": "processing",
            "billing": {
                "duration_seconds": billing["duration_seconds"],
                "billable_minutes": billing["billable_minutes"],
                "credits_charged": billing["credits_charged"],
                "is_trial": billing["is_trial"],
            },
        },
    )


@router.get("/produce-video-job/{job_id}")
async def get_produce_video_job(
    job_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """Poll a video production job."""
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    doc = await db.video_production_jobs.find_one(
        {"job_id": job_id, "user_id": user_id}, {"_id": 0}
    )
    if not doc:
        raise HTTPException(status_code=404, detail="Job not found")

    return UriResponse.get_single_data_response("produce_video_job", doc)


@router.get("/produce-video-job/{job_id}/capture-frame")
async def capture_video_frame(
    job_id: str,
    t: float = Query(default=0.0, ge=0.0),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """Extract a JPEG frame at time t (seconds) from the produced video using ffmpeg."""
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    doc = await db.video_production_jobs.find_one(
        {"job_id": job_id, "user_id": user_id}, {"output_url": 1}
    )
    if not doc or not doc.get("output_url"):
        raise HTTPException(status_code=404, detail="Job not found or video not ready")

    output_url = doc["output_url"]
    try:
        result = subprocess.run(
            [
                "ffmpeg", "-y",
                "-ss", str(t),
                "-i", output_url,
                "-vframes", "1",
                "-f", "image2pipe",
                "-vcodec", "mjpeg",
                "pipe:1",
            ],
            capture_output=True,
            timeout=30,
        )
        if not result.stdout:
            raise HTTPException(status_code=500, detail="ffmpeg produced no output")
        return Response(content=result.stdout, media_type="image/jpeg")
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Frame capture timed out")
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="ffmpeg not available on server")


@router.get("/video-frame")
async def capture_video_frame_from_url(
    video_url: str = Query(...),
    t: float = Query(default=0.0, ge=0.0),
    token: dict = Depends(JWTBearer()),
):
    """Same extraction as /produce-video-job/{id}/capture-frame, but generic over
    any video URL rather than an old-pipeline job lookup — used by the brand
    overlay position picker, which needs a real frame BEFORE a ZapCap render
    exists yet (plan-time preview uses the stitched source video; post-render
    adjustment uses the finished output — both are just a URL)."""
    if not _get_user_id(token):
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        result = subprocess.run(
            [
                "ffmpeg", "-y",
                "-ss", str(t),
                "-i", video_url,
                "-vframes", "1",
                "-f", "image2pipe",
                "-vcodec", "mjpeg",
                "pipe:1",
            ],
            capture_output=True,
            timeout=30,
        )
        if not result.stdout:
            raise HTTPException(status_code=500, detail="ffmpeg produced no output")
        return Response(content=result.stdout, media_type="image/jpeg")
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Frame capture timed out")
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="ffmpeg not available on server")


@router.post("/produce-video-job/{job_id}/start-render")
async def start_produce_video_render(
    job_id: str,
    background_tasks: BackgroundTasks,
    payload: dict = Body(default={}),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    Approve AI decisions and start the render phase.
    Called after GET /produce-video-job returns status=awaiting_review.
    Body: { "decisions": { "cuts": [...], "zooms": [...], "sound_effects": [...],
                           "broll": [...], "hook_text": "...", "music_mood": "..." } }
    Omit or send empty body to use the AI decisions as-is.
    """
    from app.agents.social_media_manager.services.video_production_service import run_render_phase

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    doc = await db.video_production_jobs.find_one(
        {"job_id": job_id, "user_id": user_id}, {"_id": 0, "status": 1, "ai_decisions": 1}
    )
    if not doc:
        raise HTTPException(status_code=404, detail="Job not found")
    if doc.get("status") != "awaiting_review":
        raise HTTPException(status_code=409, detail=f"Job is not awaiting review (status={doc.get('status')})")

    # Merge user edits on top of the stored AI decisions (user can remove/edit items)
    approved = payload.get("decisions") if payload else None
    if approved:
        await db.video_production_jobs.update_one(
            {"job_id": job_id},
            {"$set": {"ai_decisions": approved}}
        )

    await db.video_production_jobs.update_one(
        {"job_id": job_id},
        {"$set": {"status": "processing", "status_message": "Rendering…", "progress": 56}}
    )

    background_tasks.add_task(run_render_phase, job_id, db)

    return UriResponse.get_single_data_response(
        "start_render", {"job_id": job_id, "status": "processing"}
    )


class AdjustVideoBody(BaseModel):
    caption_color: Optional[str] = None
    caption_font: Optional[str] = None
    caption_text_edits: Optional[list] = None  # [{index: int, text: str}, ...]
    hook_text: Optional[str] = None
    hook_text_color: Optional[str] = None
    hook_text_size: Optional[int] = None


@router.post("/produce-video-job/{job_id}/adjust")
async def adjust_produce_video(
    job_id: str,
    body: AdjustVideoBody,
    background_tasks: BackgroundTasks,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    Re-render a completed video with light adjustments (caption colour, caption text edits).
    Reads the existing render_context, applies overrides, and re-submits to Shotstack.
    Poll GET /produce-video-job/{job_id} for the updated status and output_url.
    """
    import json as _json
    from app.agents.social_media_manager.services.video_production_service import run_render_phase
    caption_color = body.caption_color
    caption_font = body.caption_font
    caption_text_edits = body.caption_text_edits
    hook_text = body.hook_text.upper().strip() if body.hook_text else None
    hook_text_color = body.hook_text_color
    hook_text_size = body.hook_text_size

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    doc = await db.video_production_jobs.find_one({"job_id": job_id, "user_id": user_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Job not found")
    if doc.get("status") not in ("ready", "failed"):
        raise HTTPException(status_code=409, detail="Job must be in ready state to adjust")

    ctx = doc.get("render_context", {})
    if not ctx:
        raise HTTPException(status_code=400, detail="No render context — cannot re-render")

    print(f"[Adjust] job={job_id} received: caption_color={caption_color!r} caption_font={caption_font!r} caption_text_edits={'yes' if caption_text_edits else 'no'}", flush=True)
    print(f"[Adjust] ctx BEFORE: primary_color={ctx.get('primary_color')!r} caption_color={ctx.get('caption_color')!r} caption_font_family={ctx.get('caption_font_family')!r}", flush=True)

    # Apply caption text colour override — also sync karaoke highlight (primary_color)
    if caption_color:
        ctx["caption_color"] = caption_color
        ctx["primary_color"] = caption_color

    # Apply caption font family override
    if caption_font:
        ctx["caption_font_family"] = caption_font

    # Apply hook text style overrides
    if hook_text_color:
        ctx["hook_text_color"] = hook_text_color
    if hook_text_size:
        ctx["hook_text_size"] = hook_text_size

    print(f"[Adjust] ctx AFTER:  primary_color={ctx.get('primary_color')!r} caption_color={ctx.get('caption_color')!r} caption_font_family={ctx.get('caption_font_family')!r}", flush=True)

    # Apply caption text edits to the stored SRT
    if caption_text_edits:
        try:
            edits = caption_text_edits  # already a list: [{index: int, text: str}, ...]
            srt_lines = ctx.get("srt_text", "").split("\n")
            # Parse SRT into blocks: each block is [num, timing, text..., ""]
            blocks: list = []
            current: list = []
            for line in srt_lines:
                if line.strip() == "" and current:
                    blocks.append(current)
                    current = []
                else:
                    current.append(line)
            if current:
                blocks.append(current)
            # Build map from SRT 1-based sequence number → 0-based block index
            seq_to_block = {
                int(b[0].strip()): i
                for i, b in enumerate(blocks)
                if b and b[0].strip().isdigit()
            }
            # Apply text edits by SRT sequence number
            for edit in edits:
                seq = int(edit.get("index", -1))
                block_i = seq_to_block.get(seq, -1)
                new_text = str(edit.get("text", "")).strip()
                if block_i >= 0 and len(blocks[block_i]) >= 3 and new_text:
                    blocks[block_i][2] = new_text
            # Reassemble SRT — blank line between blocks (standard SRT format)
            ctx["srt_text"] = "\n\n".join("\n".join(b) for b in blocks) + "\n"
        except Exception as e:
            print(f"[Adjust] caption_text_edits parse error: {e}", flush=True)

    # Persist the updated context and reset status
    db_set: dict = {
        "render_context": ctx,
        "status": "processing",
        "status_message": "Re-rendering with your changes…",
        "progress": 60,
        "output_url": None,
    }
    if hook_text:
        db_set["ai_decisions.hook_text"] = hook_text
    await db.video_production_jobs.update_one({"job_id": job_id}, {"$set": db_set})

    background_tasks.add_task(run_render_phase, job_id, db)

    return UriResponse.get_single_data_response(
        "adjust_video", {"job_id": job_id, "status": "processing"}
    )


# ── Multi-Clip Composition (Phase 1 — Founder Story) ─────────────────────────

@router.post("/multi-clip/start")
async def multi_clip_start(
    background_tasks: BackgroundTasks,
    clips: Optional[List[UploadFile]] = File(None),
    source_url: Optional[str] = Form(None),
    story_type: str = Form("founder"),
    target_duration: int = Form(30),
    orientation: str = Form("9:16"),
    enable_music: str = Form("true"),
    music_mood: str = Form("chill"),
    music_volume: float = Form(0.12),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    Start a multi-clip composition job.
    Upload 2–10 video clips, or pass source_url to re-ingest an already-hosted
    video (e.g. re-running this pipeline on a previously stitched output —
    fetched server-side so the browser never has to fetch a third-party host
    itself and trip the CSP). System transcribes each, suggests order, then stitches.
    story_type: founder | product
    music_volume: Shotstack track volume 0.0-0.30 (0.06=quiet, 0.12=medium, 0.25=loud)
    Poll GET /multi-clip/job/{job_id} for status.
    """
    import uuid as _uuid
    from app.agents.social_media_manager.services.multi_clip_service import run_multi_clip_ingest

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    # Read all clip bytes upfront before the background task starts
    clips_data: List[tuple] = []
    if source_url:
        import httpx
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.get(source_url)
            resp.raise_for_status()
        raw = resp.content
        if len(raw) < 1000:
            raise HTTPException(status_code=400, detail="Fetched source_url appears invalid or empty")
        filename = source_url.rsplit("/", 1)[-1].split("?")[0] or "clip.mp4"
        clips_data.append((filename, raw))
    else:
        clips = clips or []
        if len(clips) < 1:
            raise HTTPException(status_code=400, detail="At least 1 clip is required")
        if len(clips) > 10:
            raise HTTPException(status_code=400, detail="Maximum 10 clips allowed")
        for clip in clips:
            raw = await clip.read()
            if len(raw) < 1000:
                raise HTTPException(status_code=400, detail=f"Clip '{clip.filename}' appears invalid or empty")
            clips_data.append((clip.filename or "clip.mp4", raw))

    job_id = str(_uuid.uuid4())
    now = datetime.utcnow().isoformat()

    await db.multi_clip_jobs.insert_one({
        "job_id": job_id,
        "user_id": user_id,
        "story_type": story_type,
        "status": "analyzing",
        "status_message": "Starting…",
        "progress": 0,
        "clips": [],
        "suggested_order": [],
        "target_duration_seconds": target_duration,
        "orientation": orientation,
        "enable_music": enable_music.lower() != "false",
        "music_mood": music_mood,
        "music_volume": max(0.0, min(0.30, float(music_volume))),
        "output_url": None,
        "render_id": None,
        "created_at": now,
        "updated_at": now,
        "completed_at": None,
    })

    background_tasks.add_task(run_multi_clip_ingest, job_id, clips_data, db)

    return UriResponse.get_single_data_response(
        "multi_clip_start", {"job_id": job_id, "status": "analyzing"}
    )


@router.post("/multi-clip/job/{job_id}/reset")
async def reset_multi_clip_job(
    job_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    Reset a completed (ready/failed) job back to awaiting_order so the user can
    reorder clips and re-stitch without starting a new job.
    Clips, script, and settings are preserved.
    """
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    doc = await db.multi_clip_jobs.find_one({"job_id": job_id, "user_id": user_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Job not found")
    if doc.get("status") not in ("ready", "failed"):
        raise HTTPException(status_code=400, detail="Only ready or failed jobs can be reset")

    await db.multi_clip_jobs.update_one(
        {"job_id": job_id},
        {"$set": {
            "status": "awaiting_order",
            "status_message": "Ready to review",
            "output_url": None,
            "render_id": None,
            "completed_at": None,
            "updated_at": datetime.utcnow().isoformat(),
        }},
    )
    return UriResponse.get_single_data_response(
        "multi_clip_reset", {"job_id": job_id, "status": "awaiting_order"}
    )


@router.get("/multi-clip/job/{job_id}")
async def get_multi_clip_job(
    job_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """Poll a multi-clip composition job."""
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    doc = await db.multi_clip_jobs.find_one(
        {"job_id": job_id, "user_id": user_id}, {"_id": 0}
    )
    if not doc:
        raise HTTPException(status_code=404, detail="Job not found")

    return UriResponse.get_single_data_response("multi_clip_job", doc)


@router.post("/multi-clip/job/{job_id}/reorder")
async def reorder_multi_clip_job(
    job_id: str,
    payload: dict = Body(...),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    Set the user's chosen clip order.
    Body: { "clip_ids": ["clip_abc", "clip_def", ...] }
    """
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    doc = await db.multi_clip_jobs.find_one(
        {"job_id": job_id, "user_id": user_id}, {"_id": 0, "clips": 1, "status": 1}
    )
    if not doc:
        raise HTTPException(status_code=404, detail="Job not found")
    if doc.get("status") not in ("awaiting_order", "ready"):
        raise HTTPException(status_code=409, detail=f"Cannot reorder in status={doc.get('status')}")

    clip_ids: List[str] = payload.get("clip_ids", [])
    clips: List[Dict] = doc.get("clips", [])

    # Update order_index per clip
    id_to_rank = {cid: rank for rank, cid in enumerate(clip_ids)}
    updated_clips = []
    for c in clips:
        c = dict(c)
        if c["clip_id"] in id_to_rank:
            c["order_index"] = id_to_rank[c["clip_id"]]
        updated_clips.append(c)

    await db.multi_clip_jobs.update_one(
        {"job_id": job_id},
        {"$set": {"clips": updated_clips, "updated_at": datetime.utcnow().isoformat()}}
    )

    return UriResponse.get_single_data_response("reorder", {"accepted": True})


class UpdateClipPositionRequest(BaseModel):
    subject_position: str  # left | center | right


@router.patch("/multi-clip/job/{job_id}/clip/{clip_id}/position")
async def update_clip_position(
    job_id: str,
    clip_id: str,
    req: UpdateClipPositionRequest,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    Override the auto-detected subject_position for one clip.
    Persisted to DB so it's used at stitch time.
    """
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")
    if req.subject_position not in ("left", "center", "right"):
        raise HTTPException(status_code=400, detail="subject_position must be left, center, or right")

    result = await db.multi_clip_jobs.update_one(
        {"job_id": job_id, "user_id": user_id, "clips.clip_id": clip_id},
        {"$set": {
            "clips.$.subject_position": req.subject_position,
            "updated_at": datetime.utcnow().isoformat(),
        }},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Job or clip not found")

    return UriResponse.get_single_data_response(
        "update_clip_position",
        {"clip_id": clip_id, "subject_position": req.subject_position},
    )


@router.post("/multi-clip/job/{job_id}/drop-clip")
async def drop_multi_clip(
    job_id: str,
    payload: dict = Body(...),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    Mark a clip as dropped (excluded from stitch).
    Body: { "clip_id": "clip_abc", "dropped": true }
    """
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    doc = await db.multi_clip_jobs.find_one(
        {"job_id": job_id, "user_id": user_id}, {"_id": 0, "clips": 1}
    )
    if not doc:
        raise HTTPException(status_code=404, detail="Job not found")

    clip_id = payload.get("clip_id")
    dropped = bool(payload.get("dropped", True))
    clips = [dict(c) for c in doc.get("clips", [])]
    for c in clips:
        if c["clip_id"] == clip_id:
            c["dropped"] = dropped

    await db.multi_clip_jobs.update_one(
        {"job_id": job_id},
        {"$set": {"clips": clips, "updated_at": datetime.utcnow().isoformat()}}
    )

    return UriResponse.get_single_data_response("drop_clip", {"clip_id": clip_id, "dropped": dropped})


@router.post("/multi-clip/job/{job_id}/stitch")
async def stitch_multi_clip_job(
    job_id: str,
    background_tasks: BackgroundTasks,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    Trigger the render/stitch phase after the user has reviewed clip order and drops.
    """
    from app.agents.social_media_manager.services.multi_clip_service import run_multi_clip_stitch

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    doc = await db.multi_clip_jobs.find_one(
        {"job_id": job_id, "user_id": user_id}, {"_id": 0, "status": 1}
    )
    if not doc:
        raise HTTPException(status_code=404, detail="Job not found")

    allowed = ("awaiting_order", "ready", "failed")
    if doc.get("status") not in allowed:
        raise HTTPException(status_code=409, detail=f"Cannot stitch in status={doc.get('status')}")

    await db.multi_clip_jobs.update_one(
        {"job_id": job_id},
        {"$set": {"status": "stitching", "status_message": "Rendering…", "progress": 70,
                  "output_url": None, "updated_at": datetime.utcnow().isoformat()}}
    )

    background_tasks.add_task(run_multi_clip_stitch, job_id, db)

    return UriResponse.get_single_data_response(
        "stitch", {"job_id": job_id, "status": "stitching"}
    )


@router.post("/multi-clip/job/{job_id}/analyze")
async def analyze_multi_clip_job(
    job_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    AI analyzes a stitched multi-clip video using existing clip transcripts/metadata
    and returns suggested cuts, zoom moments, and transition style.
    Call after job status == 'ready'.
    """
    import json as _json
    from openai import AsyncOpenAI

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    job = await db.multi_clip_jobs.find_one({"job_id": job_id, "user_id": user_id}, {"_id": 0})
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.get("status") != "ready":
        raise HTTPException(status_code=409, detail="Job must be in ready status to analyze")

    clips = job.get("clips", [])
    if not clips:
        return UriResponse.get_single_data_response("multi_clip_decisions", {
            "cuts": [], "zooms": [], "transition_style": "fade", "summary": "No clips to analyze."
        })

    # Return cached decisions applied during stitch — avoids a redundant GPT call
    if job.get("ai_decisions"):
        print(f"[MultiClip/analyze] returning cached decisions for job={job_id}", flush=True)
        return UriResponse.get_single_data_response("multi_clip_decisions", job["ai_decisions"])

    # Build per-clip time windows
    cumulative = 0.0
    clip_entries = []
    for c in clips:
        if c.get("dropped"):
            continue
        dur = float(c.get("duration_seconds") or 10)
        clip_entries.append({
            "start": cumulative,
            "end": cumulative + dur,
            "clip_type": c.get("clip_type", "speech"),
            "transcript": (c.get("transcript") or "").strip()[:300],
        })
        cumulative += dur

    total_duration = cumulative
    story_type = job.get("story_type", "founder")

    clips_text = "\n".join([
        f"Clip {i + 1} ({e['start']:.1f}s–{e['end']:.1f}s, {e['clip_type']}): "
        + (f'"{e["transcript"]}"' if e["transcript"] else "(no speech)")
        for i, e in enumerate(clip_entries)
    ])

    prompt = f"""You are a professional video editor. Analyze this {story_type} style video ({total_duration:.0f}s total) and return editing decisions.

Clips:
{clips_text}

Return ONLY a JSON object — no extra text, no markdown:
{{
  "cuts": [{{"at": <float>, "end": <float>, "reason": "<why>"}}],
  "zooms": [{{"at": <float>, "duration": <float>, "reason": "<impactful moment>"}}],
  "transition_style": "cut" | "fade" | "slide" | "zoom",
  "summary": "<one sentence summary of the video>"
}}

Rules:
- 2–4 cuts targeting filler, pauses, "um/uh", or repeated points. at >= 0, end <= {total_duration:.1f}.
- 1–3 zoom moments on the most compelling or emotional phrases. duration 1.0–3.0 s.
- Cuts must not overlap. Zooms must stay within clip bounds.
- transition_style must match the energy: founder → cut or slide, product → fade or zoom.
- Only the JSON object."""

    try:
        client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)
        resp = await client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.3,
            max_tokens=700,
        )
        raw = resp.choices[0].message.content.strip()
        # Strip markdown fences if GPT wraps the response
        if raw.startswith("```"):
            raw = "\n".join(raw.split("\n")[1:])
            raw = raw.rsplit("```", 1)[0].strip()
        decisions = _json.loads(raw)
    except Exception as exc:
        print(f"[MultiClip/analyze] GPT error: {exc}", flush=True)
        # Own independent OpenAI client, not AIService.py's — see
        # image_content_service.py's _call_dalle_api for why this matters.
        if "insufficient_quota" in str(exc):
            from app.services.AIService import _alert_openai_out_of_credit
            await _alert_openai_out_of_credit(str(exc))
        decisions = {"cuts": [], "zooms": [], "transition_style": "fade", "summary": ""}

    print(f"[MultiClip/analyze] job={job_id} cuts={len(decisions.get('cuts', []))} zooms={len(decisions.get('zooms', []))}", flush=True)
    return UriResponse.get_single_data_response("multi_clip_decisions", decisions)


class DraftScriptRequest(BaseModel):
    description: str


@router.post("/multi-clip/job/{job_id}/draft-script")
async def draft_product_script(
    job_id: str,
    req: DraftScriptRequest,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    Draft a short product video script from a user description using GPT-4o.
    Synchronous — returns the draft immediately.
    Also saves it to the job doc as script_draft / script_lines_draft.
    """
    from app.agents.social_media_manager.services.multi_clip_service import _draft_product_script

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    doc = await db.multi_clip_jobs.find_one(
        {"job_id": job_id, "user_id": user_id}, {"_id": 0, "clips": 1, "story_type": 1}
    )
    if not doc:
        raise HTTPException(status_code=404, detail="Job not found")

    if doc.get("story_type") != "product":
        raise HTTPException(status_code=409, detail="Script drafting is only for Product Story jobs")

    clip_count = len(doc.get("clips", []))
    result = await _draft_product_script(req.description, clip_count)

    await db.multi_clip_jobs.update_one(
        {"job_id": job_id},
        {"$set": {
            "story_description": req.description,
            "script_draft": result["draft"],
            "script_lines_draft": result["lines"],
            "updated_at": datetime.utcnow().isoformat(),
        }}
    )

    return UriResponse.get_single_data_response("draft_script", result)


class ApproveScriptRequest(BaseModel):
    script: str
    lines: List[str]


@router.post("/multi-clip/job/{job_id}/approve-script")
async def approve_product_script(
    job_id: str,
    req: ApproveScriptRequest,
    background_tasks: BackgroundTasks,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    Save the approved script and kick off the vision-describe + ordering phase.
    Job moves from awaiting_script → analyzing → awaiting_order.
    """
    from app.agents.social_media_manager.services.multi_clip_service import run_product_vision_phase

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    doc = await db.multi_clip_jobs.find_one(
        {"job_id": job_id, "user_id": user_id}, {"_id": 0, "status": 1, "story_type": 1}
    )
    if not doc:
        raise HTTPException(status_code=404, detail="Job not found")

    if doc.get("story_type") != "product":
        raise HTTPException(status_code=409, detail="Script approval is only for Product Story jobs")

    if doc.get("status") != "awaiting_script":
        raise HTTPException(status_code=409, detail=f"Job is not in awaiting_script status")

    await db.multi_clip_jobs.update_one(
        {"job_id": job_id},
        {"$set": {
            "script": req.script,
            "script_lines": req.lines,
            "status": "analyzing",
            "status_message": "Describing clips with AI vision…",
            "progress": 60,
            "updated_at": datetime.utcnow().isoformat(),
        }}
    )

    background_tasks.add_task(run_product_vision_phase, job_id, db)

    return UriResponse.get_single_data_response(
        "approve_script", {"job_id": job_id, "status": "analyzing"}
    )


@router.post("/fix-fractional-credits")
async def fix_fractional_credits(
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    auth: dict = Depends(flexible_auth),
):
    """
    ADMIN ENDPOINT: Fix fractional credits in database.
    Rounds all fractional credit values to integers.

    Bulk-rewrites every wallet and credit_transactions record — gated behind
    the same billing-admin allowlist as PATCH /video-editing/pricing (see
    _is_billing_admin above). The version this was ported from had no auth
    check at all despite the "ADMIN ENDPOINT" label.
    """
    if not _is_billing_admin(auth):
        raise HTTPException(status_code=403, detail="Not authorized to run this operation.")
    try:
        # First, check for fractional values
        sample_wallet = await db.user_credits.find_one({})
        print(f"📊 Sample wallet before fix: {sample_wallet}")

        # Count wallets with fractional values
        fractional_count = await db.user_credits.count_documents({
            "$or": [
                {"subscription_credits": {"$type": "double"}},
                {"bonus_credits": {"$type": "double"}},
                {"credits_remaining": {"$type": "double"}}
            ]
        })
        print(f"📊 Found {fractional_count} wallets with fractional (double) values")

        # Fix user_credits collection
        result = await db.user_credits.update_many(
            {},
            [
                {"$set": {
                    "subscription_credits": {"$toInt": {"$round": "$subscription_credits"}},
                    "bonus_credits": {"$toInt": {"$round": "$bonus_credits"}},
                    "total_credits": {"$toInt": {"$round": "$total_credits"}},
                    "credits_used": {"$toInt": {"$round": "$credits_used"}},
                    "credits_remaining": {"$toInt": {"$round": "$credits_remaining"}}
                }}
            ]
        )
        wallets_fixed = result.modified_count
        print(f"✅ Modified {wallets_fixed} wallets")

        # Fix credit_transactions collection
        tx_result = await db.credit_transactions.update_many(
            {},
            [
                {"$set": {
                    "amount": {"$toInt": {"$round": "$amount"}},
                    "balance_before": {"$toInt": {"$round": "$balance_before"}},
                    "balance_after": {"$toInt": {"$round": "$balance_after"}}
                }}
            ]
        )
        transactions_fixed = tx_result.modified_count

        return UriResponse.get_single_data_response(
            "fix_fractional_credits",
            {
                "wallets_fixed": wallets_fixed,
                "transactions_fixed": transactions_fixed
            },
            f"Fixed {wallets_fixed} wallets and {transactions_fixed} transactions"
        )
    except Exception as e:
        print(f"❌ fix_fractional_credits error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ── Submagic Video Production ─────────────────────────────────────────────────

async def _mix_music_into_video(video_url: str, music_url: str, mute_original: bool = False) -> Optional[str]:
    """Download Submagic output + Cloudinary music, mix with ffmpeg, upload result to Cloudinary.

    mute_original=True drops the original audio entirely and uses the music
    track as the sole audio, instead of mixing it in under the existing voice.
    """
    import tempfile
    import asyncio as _asyncio
    import os as _os
    import uuid as _uuid
    import httpx as _httpx
    from app.agents.social_media_manager.services.video_production_service import _upload_to_cloudinary

    try:
        async with _httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
            video_resp = await client.get(video_url)
            music_resp = await client.get(music_url)

        if video_resp.status_code != 200:
            print(f"[SubmagicMusic] video download failed {video_resp.status_code}", flush=True)
            return None
        if music_resp.status_code != 200:
            print(f"[SubmagicMusic] music download failed {music_resp.status_code}", flush=True)
            return None

        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as vf:
            vf.write(video_resp.content)
            video_tmp = vf.name
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as mf:
            mf.write(music_resp.content)
            music_tmp = mf.name

        output_path = f"/tmp/submagic-mixed-{_uuid.uuid4().hex[:8]}.mp4"

        if mute_original:
            ffmpeg_args = [
                "ffmpeg", "-y",
                "-i", video_tmp,
                "-stream_loop", "-1", "-i", music_tmp,
                "-map", "0:v", "-map", "1:a",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                "-shortest",
                output_path,
            ]
        else:
            ffmpeg_args = [
                "ffmpeg", "-y",
                "-i", video_tmp,
                "-stream_loop", "-1", "-i", music_tmp,
                "-filter_complex", "[0:a]volume=2.0[va];[1:a]volume=0.3[ma];[va][ma]amix=inputs=2:duration=first[a]",
                "-map", "0:v", "-map", "[a]",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                "-shortest",
                output_path,
            ]

        proc = await _asyncio.create_subprocess_exec(
            *ffmpeg_args,
            stdout=_asyncio.subprocess.DEVNULL,
            stderr=_asyncio.subprocess.PIPE,
        )
        _, stderr = await _asyncio.wait_for(proc.communicate(), timeout=300)

        if proc.returncode != 0:
            print(f"[SubmagicMusic] ffmpeg failed: {stderr.decode()[-500:]}", flush=True)
            for p in [video_tmp, music_tmp, output_path]:
                try: _os.unlink(p)
                except: pass
            return None

        with open(output_path, "rb") as f:
            mixed_bytes = f.read()

        for p in [video_tmp, music_tmp, output_path]:
            try: _os.unlink(p)
            except: pass

        public_id = f"submagic-mixed-{_uuid.uuid4().hex[:12]}"
        return await _upload_to_cloudinary(mixed_bytes, public_id)

    except Exception as e:
        print(f"[SubmagicMusic] error: {e}", flush=True)
        return None


def _wrap_for_drawtext(text: str, video_width: int, fontsize: int) -> tuple:
    """
    Wrap hook text to at most 2 lines so it never overflows the video's actual
    width, shrinking fontsize in steps if it still wouldn't fit. drawtext has
    no auto-wrap of its own — a fixed fontsize with no wrapping (the original
    bug here) overflows past both edges for anything longer than a couple words,
    especially on a narrow/vertical video. ~0.65x fontsize per character is a
    deliberately generous average-width estimate for DejaVu Sans Bold (erring
    toward wrapping too eagerly rather than risking overflow again) — doesn't
    need to be exact, box=1 pads around whatever renders.
    """
    margin = 120  # total horizontal padding to keep text off the video edges
    usable_width = max(video_width - margin, 200)
    words = text.split()

    size = fontsize
    lines: list = []
    for _ in range(6):
        max_chars = max(int(usable_width / (size * 0.65)), 4)
        lines = []
        line = ""
        for word in words:
            candidate = (line + " " + word).strip()
            if len(candidate) <= max_chars:
                line = candidate
            else:
                if line:
                    lines.append(line)
                line = word
        if line:
            lines.append(line)
        if len(lines) <= 2:
            break
        size = int(size * 0.85)

    return "\n".join(lines[:2]), size


async def _image_to_video_clip(
    image_bytes: bytes,
    duration_seconds: float,
    width: int = 1080,
    height: int = 1920,
) -> Optional[bytes]:
    """Turn a still image into a silent MP4 that holds the image for
    duration_seconds — lets a photo drop into a b-roll slot the same way a
    video clip does (ZapCap's customBrolls API takes clip URLs with a
    startTime/endTime window; a raw image has no timeline of its own)."""
    import tempfile
    import asyncio as _asyncio
    import os as _os
    import uuid as _uuid

    duration_seconds = max(0.5, min(duration_seconds, 30.0))

    with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as imf:
        imf.write(image_bytes)
        image_tmp = imf.name

    output_path = f"/tmp/img-broll-{_uuid.uuid4().hex[:8]}.mp4"
    try:
        proc = await _asyncio.create_subprocess_exec(
            "ffmpeg", "-y",
            "-loop", "1", "-i", image_tmp,
            "-t", str(duration_seconds),
            "-vf", f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                   f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,format=yuv420p",
            "-r", "30",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            output_path,
            stdout=_asyncio.subprocess.DEVNULL,
            stderr=_asyncio.subprocess.PIPE,
        )
        _, stderr = await _asyncio.wait_for(proc.communicate(), timeout=60)

        if proc.returncode != 0:
            print(f"[ImageToVideo] ffmpeg failed: {stderr.decode()[-500:]}", flush=True)
            return None

        with open(output_path, "rb") as f:
            return f.read()
    finally:
        for p in [image_tmp, output_path]:
            try: _os.unlink(p)
            except: pass


async def _add_hook_text_overlay(
    video_url: str,
    hook_text: str,
    video_width: Optional[int] = None,
    color: str = "#ffffff",
) -> Optional[str]:
    """Download a finished video, burn hook_text into the first 2.5s via FFmpeg drawtext, re-upload to Cloudinary."""
    import tempfile
    import asyncio as _asyncio
    import os as _os
    import uuid as _uuid
    import httpx as _httpx
    from app.agents.social_media_manager.services.video_production_service import _upload_to_cloudinary

    try:
        async with _httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
            video_resp = await client.get(video_url)

        if video_resp.status_code != 200:
            print(f"[HookOverlay] video download failed {video_resp.status_code}", flush=True)
            return None

        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as vf:
            vf.write(video_resp.content)
            video_tmp = vf.name

        # video_width (from the job doc) reflects the ORIGINAL upload, probed before
        # ZapCap touched it — its actual output can differ in resolution. Probe the
        # real downloaded output file directly so wrapping is never wrong/stale.
        from app.agents.social_media_manager.services.multi_clip_service import _probe_clip
        probed = await _probe_clip(video_tmp)
        actual_width = probed.get("width") or video_width or 1080

        wrapped_text, fontsize = _wrap_for_drawtext(hook_text, actual_width, 52)
        print(f"[HookOverlay] video_width={actual_width} fontsize={fontsize} text={wrapped_text!r}", flush=True)

        with tempfile.NamedTemporaryFile(suffix=".txt", mode="w", delete=False) as tf:
            tf.write(wrapped_text)
            text_tmp = tf.name

        output_path = f"/tmp/hook-overlay-{_uuid.uuid4().hex[:8]}.mp4"
        hex_color = (color or "#ffffff").lstrip("#")
        if len(hex_color) != 6 or any(c not in "0123456789abcdefABCDEF" for c in hex_color):
            hex_color = "ffffff"
        ffmpeg_color = f"0x{hex_color}"
        drawtext = (
            "drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:"
            f"textfile={text_tmp}:fontsize={fontsize}:fontcolor={ffmpeg_color}:line_spacing=6:"
            "x=(w-text_w)/2:y=100:enable='between(t,0,2.5)':"
            "box=1:boxcolor=black@0.5:boxborderw=12"
        )

        proc = await _asyncio.create_subprocess_exec(
            "ffmpeg", "-y",
            "-i", video_tmp,
            "-vf", drawtext,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-c:a", "copy",
            output_path,
            stdout=_asyncio.subprocess.DEVNULL,
            stderr=_asyncio.subprocess.PIPE,
        )
        _, stderr = await _asyncio.wait_for(proc.communicate(), timeout=300)

        if proc.returncode != 0:
            print(f"[HookOverlay] ffmpeg failed: {stderr.decode()[-500:]}", flush=True)
            for p in [video_tmp, text_tmp, output_path]:
                try: _os.unlink(p)
                except: pass
            return None

        with open(output_path, "rb") as f:
            overlaid_bytes = f.read()

        for p in [video_tmp, text_tmp, output_path]:
            try: _os.unlink(p)
            except: pass

        public_id = f"hook-overlay-{_uuid.uuid4().hex[:12]}"
        return await _upload_to_cloudinary(overlaid_bytes, public_id)

    except Exception as e:
        print(f"[HookOverlay] error: {e}", flush=True)
        return None


_LOGO_POSITIONS = {
    "top_left":     "10:10",
    "top_right":    "W-w-10:10",
    "bottom_left":  "10:H-h-10",
    "bottom_right": "W-w-10:H-h-10",
}


def _overlay_timing_clause(timing: str, duration: float) -> str:
    """Maps a plain timing choice to an ffmpeg drawtext/overlay `enable` clause.
    'whole' returns '' (no clause — always on), matching how _add_hook_text_overlay
    only sets `enable` when it actually wants a time window."""
    if timing == "end":
        start = max(duration - 4.0, 0.0)
        return f":enable='between(t,{start:.2f},{duration:.2f})'"
    if timing == "start":
        return ":enable='between(t,0,3)'"
    if timing == "last_few":
        start = max(duration - 3.0, 0.0)
        return f":enable='between(t,{start:.2f},{duration:.2f})'"
    return ""  # 'whole'


async def _add_brand_overlay(
    video_url: str,
    logo_url: Optional[str],
    logo_position: str,
    logo_timing: str,
    contact_text: Optional[str],
    contact_position: str,
    contact_timing: str,
    brand_name: str = "",
    brand_color: str = "#CD1B78",
    video_width: Optional[int] = None,
    logo_size: str = "small",
) -> Optional[str]:
    """Download a finished video, burn a logo (or, if none on file, a text
    wordmark of the brand name) plus an optional short contact line into it, and
    re-upload. Same download → ffmpeg → reupload shape as _add_hook_text_overlay/
    _mix_music_into_video — a compositing pass on the already-rendered output,
    never touching ZapCap. Best-effort throughout: any single piece failing
    (logo download, background removal, drawtext) falls back to skipping that
    piece rather than blocking the whole render."""
    import tempfile
    import asyncio as _asyncio
    import os as _os
    import uuid as _uuid
    import httpx as _httpx
    from app.agents.social_media_manager.services.video_production_service import _upload_to_cloudinary
    from app.agents.social_media_manager.services.multi_clip_service import _probe_clip

    if not logo_url and not contact_text and not brand_name:
        return None

    video_tmp = logo_tmp = text_tmp = contact_text_tmp = output_path = None
    try:
        async with _httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
            video_resp = await client.get(video_url)
        if video_resp.status_code != 200:
            print(f"[BrandOverlay] video download failed {video_resp.status_code}", flush=True)
            return None
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as vf:
            vf.write(video_resp.content)
            video_tmp = vf.name

        probed = await _probe_clip(video_tmp)
        actual_width = probed.get("width") or video_width or 1080
        duration = probed.get("duration") or 0.0

        # Resolve the logo — download it, and if it has no transparency and
        # remove.bg is configured, best-effort clean it up first. Any failure
        # here just means the plain original logo is used (with its own backing
        # plate below for contrast), never blocks the render.
        if logo_url:
            resolved_logo_url = logo_url
            try:
                from PIL import Image
                import io as _io
                async with _httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
                    logo_probe_resp = await client.get(logo_url)
                probe_img = Image.open(_io.BytesIO(logo_probe_resp.content))
                has_alpha = probe_img.mode in ("RGBA", "LA") or (
                    probe_img.mode == "P" and "transparency" in probe_img.info
                )
                if not has_alpha and _os.environ.get("REMOVEBG_API_KEY"):
                    from app.utils.background_removal import remove_background
                    cleaned_url = await remove_background(logo_url, method="removebg")
                    if cleaned_url:
                        resolved_logo_url = cleaned_url
            except Exception as e:
                print(f"[BrandOverlay] logo transparency check skipped: {e}", flush=True)

            try:
                async with _httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
                    logo_resp = await client.get(resolved_logo_url)
                if logo_resp.status_code == 200:
                    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as lf:
                        lf.write(logo_resp.content)
                        logo_tmp = lf.name
            except Exception as e:
                print(f"[BrandOverlay] logo download failed: {e}", flush=True)

        ffmpeg_inputs = ["-i", video_tmp]
        filters: list[str] = []
        cur = "0:v"
        input_idx = 1

        if logo_tmp:
            ffmpeg_inputs += ["-i", logo_tmp]
            xy = _LOGO_POSITIONS.get(logo_position, _LOGO_POSITIONS["bottom_right"])
            clause = _overlay_timing_clause(logo_timing, duration)
            # Same small/medium/large -> % of frame width mapping as the
            # image-overlay path (ImageContentService._overlay_logo) — this
            # was hardcoded to a fixed 120px regardless of logo_size, which
            # is why a brand's "large" logo choice never showed up any
            # bigger in a video than "small" did.
            logo_size_pct = {"small": 0.08, "medium": 0.12, "large": 0.16}.get(logo_size, 0.08)
            logo_target_w = max(40, int(actual_width * logo_size_pct))
            filters.append(f"[{input_idx}:v]scale={logo_target_w}:trunc(ow/a/2)*2,format=rgba[logo]")
            filters.append(f"[{cur}][logo]overlay={xy}{clause}[v1]")
            cur = "v1"
            input_idx += 1
        elif brand_name:
            # No logo on file — a plain text wordmark of the business name stands
            # in for it, same drawtext mechanism as the contact line below.
            hex_color = (brand_color or "#CD1B78").lstrip("#")
            if len(hex_color) != 6 or any(c not in "0123456789abcdefABCDEF" for c in hex_color):
                hex_color = "CD1B78"
            with tempfile.NamedTemporaryFile(suffix=".txt", mode="w", delete=False) as tf:
                tf.write(brand_name[:40])
                text_tmp = tf.name
            xy = {
                "top_left": "x=20:y=20", "top_right": "x=w-text_w-20:y=20",
                "bottom_left": "x=20:y=h-th-20", "bottom_right": "x=w-text_w-20:y=h-th-20",
            }.get(logo_position, "x=w-text_w-20:y=h-th-20")
            clause = _overlay_timing_clause(logo_timing, duration)
            filters.append(
                f"[{cur}]drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:"
                f"textfile={text_tmp}:fontsize=32:fontcolor=0x{hex_color}:{xy}{clause}:"
                "box=1:boxcolor=white@0.6:boxborderw=8[v1]"
            )
            cur = "v1"

        if contact_text:
            with tempfile.NamedTemporaryFile(suffix=".txt", mode="w", delete=False) as ctf:
                ctf.write(contact_text[:60])
                contact_text_tmp = ctf.name
            y = "y=40" if contact_position == "top_center" else "y=h-th-40"
            clause = _overlay_timing_clause(contact_timing, duration)
            filters.append(
                f"[{cur}]drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:"
                f"textfile={contact_text_tmp}:fontsize=36:fontcolor=white:x=(w-text_w)/2:{y}{clause}:"
                "box=1:boxcolor=black@0.55:boxborderw=14[vout]"
            )
            cur = "vout"

        if not filters:
            return None  # nothing to actually burn in

        # Relabel the last filter's output to [vout] if it isn't already, so the
        # -map below is always correct regardless of which branches ran.
        if cur != "vout":
            filters[-1] = filters[-1].replace(f"[{cur}]", "[vout]")
            cur = "vout"

        output_path = f"/tmp/brand-overlay-{_uuid.uuid4().hex[:8]}.mp4"
        proc = await _asyncio.create_subprocess_exec(
            "ffmpeg", "-y", *ffmpeg_inputs,
            "-filter_complex", ";".join(filters),
            "-map", f"[{cur}]", "-map", "0:a?",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-c:a", "copy",
            output_path,
            stdout=_asyncio.subprocess.DEVNULL,
            stderr=_asyncio.subprocess.PIPE,
        )
        _, stderr = await _asyncio.wait_for(proc.communicate(), timeout=300)

        if proc.returncode != 0:
            print(f"[BrandOverlay] ffmpeg failed: {stderr.decode()[-500:]}", flush=True)
            return None

        with open(output_path, "rb") as f:
            overlaid_bytes = f.read()

        public_id = f"brand-overlay-{_uuid.uuid4().hex[:12]}"
        return await _upload_to_cloudinary(overlaid_bytes, public_id)

    except Exception as e:
        print(f"[BrandOverlay] error: {e}", flush=True)
        return None
    finally:
        for p in [video_tmp, logo_tmp, text_tmp, contact_text_tmp, output_path]:
            if p:
                try: _os.unlink(p)
                except: pass


async def _resolve_brand_overlay_context(
    user_id: str, db: AsyncIOMotorDatabase, ctx: dict, contact_source: str, custom_contact_text: str
) -> dict:
    """Resolve a brand's logo/contact for the overlay from data already on
    file — shared by zapcap_produce (submit time) and
    /video-brand-overlay/adjust (post-render adjustment) so the two never
    drift. Fails soft to an all-empty result; the caller's own try/except
    (or _add_brand_overlay's own no-op-when-nothing-to-burn guard) handles
    that gracefully."""
    result = {"logo_url": None, "logo_size": "small", "contact_text": None, "brand_name": "", "brand_color": "#CD1B78"}
    try:
        active_brand_id = ctx["brand_id"]
        profile_result = await BrandProfileService.get(user_id, db, brand_id=active_brand_id)
        profile_data = (profile_result.get("responseData") or {}) if profile_result.get("status") else {}
        brand_ctx = BrandProfileService.to_brand_context(profile_data)
        result["logo_url"] = brand_ctx.get("logo_url") or None
        result["logo_size"] = brand_ctx.get("logo_size") or "small"
        result["brand_name"] = brand_ctx.get("brand_name") or ""
        colors = brand_ctx.get("brand_colors") or []
        result["brand_color"] = colors[0] if colors else "#CD1B78"

        if contact_source == "custom":
            result["contact_text"] = custom_contact_text.strip()[:60] or None
        elif contact_source == "website":
            result["contact_text"] = brand_ctx.get("default_link") or None
        elif contact_source in ("whatsapp", "whatsapp_prefixed"):
            from app.agents.jane_ads.whatsapp import get_brand_whatsapp, get_connected_whatsapp
            # get_brand_whatsapp is the Jane+Ads-specific per-brand setting; most
            # brands have never touched that settings screen, so fall back to
            # whatever number the user connected at signup (users.whatsapp_phone)
            # before giving up — the same fallback chain jane_ads/whatsapp.py's
            # own module docstring intends, just never wired in here.
            wa_number = await get_brand_whatsapp(db, active_brand_id) or await get_connected_whatsapp(db, user_id)
            if wa_number:
                # Digits-only (normalize_wa_number strips "+") is correct for a
                # wa.me link, but reads wrong burned into video as visible text —
                # display form always shows the leading "+".
                display_number = f"+{wa_number}" if not wa_number.startswith("+") else wa_number
                result["contact_text"] = f"Message us: {display_number}" if contact_source == "whatsapp_prefixed" else display_number
    except Exception as e:
        print(f"[BrandOverlay] context resolution failed, skipping: {e}", flush=True)
    return result


@router.post("/video-brand-overlay/adjust")
async def video_brand_overlay_adjust(
    job_id: str = Form(...),
    logo_position: str = Form("bottom_right"),
    logo_timing: str = Form("whole"),
    contact_source: str = Form("none"),
    custom_contact_text: str = Form(""),
    contact_position: str = Form("bottom_center"),
    contact_timing: str = Form("end"),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
    ctx: dict = Depends(get_active_brand_context),
):
    """Recompute the brand overlay against the job's stored
    pre_overlay_output_url — a compositing-only pass, no ZapCap resubmission.
    This is spec §9's "near-instant adjustment" goal, already true for free:
    it's the same download->ffmpeg->reupload pattern hook-text/music/voiceover
    already use, never a full re-render."""
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    job = await db["zapcap_jobs"].find_one({"job_id": job_id, "user_id": user_id})
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    base_url = job.get("pre_overlay_output_url") or job.get("final_output_url") or job.get("output_url")
    if not base_url:
        raise HTTPException(status_code=400, detail="This video hasn't finished rendering yet")

    resolved = await _resolve_brand_overlay_context(user_id, db, ctx, contact_source, custom_contact_text)

    overlaid_url = await _add_brand_overlay(
        base_url,
        resolved["logo_url"],
        logo_position,
        logo_timing,
        resolved["contact_text"],
        contact_position,
        contact_timing,
        brand_name=resolved["brand_name"],
        brand_color=resolved["brand_color"],
        video_width=job.get("video_width"),
        logo_size=resolved["logo_size"],
    )
    if not overlaid_url:
        raise HTTPException(status_code=502, detail="Could not apply the overlay — please try again.")

    await db["zapcap_jobs"].update_one(
        {"job_id": job_id},
        {"$set": {
            "final_output_url": overlaid_url,
            "brand_overlay_enabled": True,
            "logo_position": logo_position,
            "logo_timing": logo_timing,
            "brand_overlay_contact_text": resolved["contact_text"],
            "contact_position": contact_position,
            "contact_timing": contact_timing,
        }},
    )
    return UriResponse.get_single_data_response("zapcap_job", {"output_url": overlaid_url})


@router.post("/submagic-produce")
async def submagic_produce(
    video: UploadFile = File(...),
    template_name: str = Form("Sara"),
    language: str = Form("en"),
    remove_silence_pace: Optional[str] = Form(None),
    magic_zooms: bool = Form(False),
    magic_brolls: bool = Form(False),
    clean_audio: bool = Form(False),
    remove_bad_takes: bool = Form(False),
    enable_music: bool = Form(False),
    custom_music: Optional[UploadFile] = File(None),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """Upload a video to Submagic for AI-powered captioning and editing."""
    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    api_key = settings.SUBMAGIC_API_KEY
    if not api_key:
        raise HTTPException(status_code=503, detail="Submagic API key not configured")

    from datetime import datetime, timezone
    import uuid as _uuid
    from app.agents.social_media_manager.services.video_production_service import (
        _upload_to_cloudinary,
        _upload_audio_to_cloudinary,
    )
    from app.services.VideoBillingService import (
        charge_for_video_job,
        refund_video_job,
        insufficient_credits_response,
        probe_duration_strict,
        duration_undetectable_response,
    )

    job_id = _uuid.uuid4().hex
    now = datetime.now(timezone.utc).isoformat()

    video_bytes = await video.read()
    if not video_bytes:
        raise HTTPException(status_code=400, detail="Empty video file")

    # Video Editing Billing PRD §11: don't charge if duration can't be detected.
    # to_thread — see produce_video's identical call for why (blocking
    # ffprobe subprocess call freezing the whole event loop otherwise).
    duration_seconds = await asyncio.to_thread(probe_duration_strict, video_bytes)
    if duration_seconds is None:
        return JSONResponse(status_code=422, content=duration_undetectable_response())

    # PRD: charge before submitting for processing.
    billing = await charge_for_video_job(
        user_id=user_id, duration_seconds=duration_seconds, job_id=job_id, reason="video_editing"
    )
    if not billing["success"]:
        return JSONResponse(status_code=402, content=await insufficient_credits_response(billing))

    # Upload to Cloudinary to get a publicly accessible URL for Submagic
    public_id = f"submagic-{_uuid.uuid4().hex[:12]}"
    cloudinary_url = await _upload_to_cloudinary(video_bytes, public_id)
    if not cloudinary_url:
        await refund_video_job(user_id, job_id, billing, reason="refund")
        raise HTTPException(status_code=502, detail="Could not upload video to storage")

    # Upload music to Cloudinary
    music_url = None
    if enable_music and custom_music:
        music_bytes = await custom_music.read()
        if music_bytes:
            music_url = await _upload_audio_to_cloudinary(music_bytes, f"submagic-{job_id}")
            if not music_url:
                print("[SubmagicMusic] Cloudinary upload failed — continuing without music", flush=True)

    import httpx as _httpx
    payload: dict = {
        "title": (video.filename or "Produced Video").rsplit(".", 1)[0],
        "language": language,
        "videoUrl": cloudinary_url,
        "templateName": template_name,
    }
    if remove_silence_pace and remove_silence_pace != "off":
        payload["removeSilencePace"] = remove_silence_pace
    if magic_zooms:
        payload["magicZooms"] = True
    if magic_brolls:
        payload["magicBrolls"] = True
    if clean_audio:
        payload["cleanAudio"] = True
    if remove_bad_takes:
        payload["removeBadTakes"] = True

    try:
        async with _httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                "https://api.submagic.co/v1/projects",
                headers={"x-api-key": api_key, "Content-Type": "application/json"},
                json=payload,
            )
            if resp.status_code != 201:
                print(f"[Submagic] create error {resp.status_code}: {resp.text}", flush=True)
                await refund_video_job(user_id, job_id, billing, reason="refund")
                # Live-confirmed real case: Submagic's own account ran dry
                # (402 INSUFFICIENT_CREDITS) and this surfaced as a bare, misleading
                # 502 "Bad Gateway" — looked like an infra outage, sent debugging in
                # the wrong direction entirely, when it was really an external
                # vendor billing issue with a clear message sitting right there in
                # the response. Pass through Submagic's own status/message for any
                # 4xx (a real, actionable client-side condition — bad credits, bad
                # payload) instead of flattening everything into an opaque 502;
                # keep 502 only for Submagic's own 5xx/unexpected failures, which
                # genuinely are "the upstream is having a bad day."
                try:
                    submagic_message = resp.json().get("message") or resp.text
                except Exception:
                    submagic_message = resp.text
                status = resp.status_code if 400 <= resp.status_code < 500 else 502
                raise HTTPException(status_code=status, detail=f"Submagic error: {submagic_message}")
            project = resp.json()
    except _httpx.RequestError as exc:
        await refund_video_job(user_id, job_id, billing, reason="refund")
        raise HTTPException(status_code=502, detail=f"Submagic unreachable: {exc}")

    project_id = project["id"]

    job_doc: dict = {
        "job_id": job_id,
        "project_id": project_id,
        "user_id": user_id,
        "status": "processing",
        "template_name": template_name,
        "created_at": now,
        "billing_duration_seconds": billing["duration_seconds"],
        "billing_billable_minutes": billing["billable_minutes"],
        "billing_credits_charged": billing["credits_charged"],
        "billing_is_trial": billing["is_trial"],
        "billing_status": "charged",
    }
    if music_url:
        job_doc["music_url"] = music_url

    await db["submagic_jobs"].insert_one(job_doc)

    print(f"[Submagic] job {job_id} → project {project_id} music={'yes' if music_url else 'no'}", flush=True)
    return UriResponse.get_single_data_response(
        "submagic_job",
        {
            "job_id": job_id,
            "billing": {
                "duration_seconds": billing["duration_seconds"],
                "billable_minutes": billing["billable_minutes"],
                "credits_charged": billing["credits_charged"],
                "is_trial": billing["is_trial"],
            },
        },
    )


@router.get("/submagic-job/{job_id}")
async def get_submagic_job(
    job_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """Poll a Submagic production job for status and output URL."""
    from app.services.VideoBillingService import refund_video_job, VideoBillingResult

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    job = await db["submagic_jobs"].find_one({"job_id": job_id, "user_id": user_id}, {"_id": 0})
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    # Already finished with music mixed — serve cached result
    if job.get("final_output_url"):
        return UriResponse.get_single_data_response("submagic_job", {
            "status": "completed",
            "output_url": job["final_output_url"],
            "failure_reason": None,
        })

    api_key = settings.SUBMAGIC_API_KEY
    if not api_key:
        raise HTTPException(status_code=503, detail="Submagic API key not configured")

    import httpx as _httpx
    project_id = job["project_id"]

    try:
        async with _httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                f"https://api.submagic.co/v1/projects/{project_id}",
                headers={"x-api-key": api_key},
            )
            if resp.status_code != 200:
                raise HTTPException(status_code=502, detail=f"Submagic error: {resp.text}")
            project = resp.json()
    except _httpx.RequestError as exc:
        raise HTTPException(status_code=502, detail=f"Submagic unreachable: {exc}")

    status = project.get("status", "processing")
    output_url = project.get("downloadUrl") or project.get("directUrl")
    failure_reason = project.get("failureReason")

    await db["submagic_jobs"].update_one(
        {"job_id": job_id},
        {"$set": {"status": status, "output_url": output_url}},
    )

    # Video Editing Billing PRD FR-10: refund when Submagic's own async
    # processing fails, not just when the initial submit call fails. The
    # atomic filter on billing_status="charged" claims the refund exactly
    # once even if this poll fires again (or races another poll) before the
    # update below lands — a second poll simply won't match and no-ops.
    if status == "failed":
        claimed = await db["submagic_jobs"].find_one_and_update(
            {"job_id": job_id, "billing_status": "charged"},
            {"$set": {"billing_status": "refunded"}},
        )
        if claimed:
            await refund_video_job(
                user_id, job_id,
                VideoBillingResult(
                    success=True,
                    is_trial=claimed["billing_is_trial"],
                    duration_seconds=claimed["billing_duration_seconds"],
                    billable_minutes=claimed["billing_billable_minutes"],
                    credits_charged=claimed["billing_credits_charged"],
                    credits_remaining=None,
                    error=None,
                ),
                reason="refund",
            )

    # When complete and music was requested, mix it in and cache the result
    if status == "completed" and output_url and job.get("music_url"):
        print(f"[SubmagicMusic] mixing music into job {job_id}", flush=True)
        mixed_url = await _mix_music_into_video(output_url, job["music_url"])
        if mixed_url:
            await db["submagic_jobs"].update_one(
                {"job_id": job_id},
                {"$set": {"final_output_url": mixed_url}},
            )
            output_url = mixed_url
            print(f"[SubmagicMusic] done → {mixed_url[:60]}", flush=True)
        else:
            print(f"[SubmagicMusic] mix failed — returning raw Submagic URL", flush=True)

    return UriResponse.get_single_data_response("submagic_job", {
        "status": status,
        "output_url": output_url,
        "failure_reason": failure_reason,
    })


# ── ZapCap ────────────────────────────────────────────────────────────────────

_ZAPCAP_BASE = "https://api.zapcap.ai"


async def _zapcap_headers() -> dict:
    key = settings.ZAPCAP_API_KEY
    if not key:
        raise HTTPException(status_code=503, detail="ZAPCAP_API_KEY not configured")
    return {"x-api-key": key, "Accept": "application/json"}


@router.get("/zapcap-templates")
async def zapcap_templates(token: dict = Depends(flexible_token)):
    import httpx
    headers = await _zapcap_headers()
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(f"{_ZAPCAP_BASE}/templates", headers=headers)
    if r.status_code != 200:
        raise HTTPException(status_code=502, detail=f"ZapCap templates failed: {r.text}")
    return UriResponse.get_single_data_response("zapcap_templates", {"templates": r.json()})


@router.post("/zapcap-produce")
async def zapcap_produce(
    video: Optional[UploadFile] = File(None),
    source_url: Optional[str] = Form(None),
    template_id: str = Form("beast"),
    language: str = Form("en"),
    output_mode: str = Form("composited"),
    quality: str = Form("standard"),
    enable_broll: str = Form("false"),
    captions_enabled: str = Form("true"),
    enable_music: str = Form("false"),
    enable_hook_text: str = Form("false"),
    custom_hook_text: str = Form(""),
    hook_text_color: str = Form("#ffffff"),
    caption_style: str = Form("bold"),
    custom_music: Optional[UploadFile] = File(None),
    music_source: str = Form("upload"),
    mute_original_audio: str = Form("false"),
    purpose: str = Form("general"),
    custom_broll_clips: List[UploadFile] = File(default=[]),
    custom_broll_placements: Optional[str] = Form(None),  # JSON: [{"clipIndex":0,"startTime":5.0,"duration":4}]
    custom_broll_estimated_duration: float = Form(60.0),
    enable_brand_overlay: str = Form("false"),
    logo_position: str = Form("bottom_right"),
    logo_timing: str = Form("whole"),
    contact_source: str = Form("none"),  # whatsapp | whatsapp_prefixed | website | custom | none
    custom_contact_text: str = Form(""),
    contact_position: str = Form("bottom_center"),
    contact_timing: str = Form("end"),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
    ctx: dict = Depends(get_flexible_brand_context),
):
    import uuid as _uuid
    import httpx
    from datetime import datetime, timezone
    from app.agents.social_media_manager.services.video_production_service import (
        _upload_to_cloudinary,
        _upload_audio_to_cloudinary,
    )
    from app.agents.social_media_manager.services.multi_clip_service import _probe_clip
    from app.services.VideoBillingService import (
        charge_for_video_job,
        refund_video_job,
        insufficient_credits_response,
        duration_undetectable_response,
    )

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    job_id = _uuid.uuid4().hex
    now = datetime.now(timezone.utc).isoformat()

    # Resolve video URL — either upload the file to Cloudinary or use the provided URL directly
    if video is not None:
        video_bytes = await video.read()
        video_public_id = f"zapcap-input-{job_id}"
        video_url = await _upload_to_cloudinary(video_bytes, video_public_id)
    elif source_url:
        video_url = source_url
        print(f"[ZapCap] using source_url directly: {source_url[:80]}", flush=True)
    else:
        raise HTTPException(status_code=400, detail="Provide either a video file or source_url")

    # Video Editing Billing PRD: probe duration up front (also gives us
    # dimensions for the transparent-output case below, one ffprobe instead
    # of two) and charge before any paid ZapCap call is made.
    probe = await _probe_clip(video_url)
    probed_width, probed_height = probe.get("width", 0), probe.get("height", 0)
    duration_seconds = probe.get("duration", 0)

    # PRD §11: _probe_clip returns duration=0 on probe failure — don't charge
    # for a video whose duration couldn't be detected.
    if not duration_seconds or duration_seconds <= 0:
        return JSONResponse(status_code=422, content=duration_undetectable_response())

    billing = await charge_for_video_job(
        user_id=user_id, duration_seconds=duration_seconds, job_id=job_id, reason="video_editing"
    )
    if not billing["success"]:
        return JSONResponse(status_code=402, content=await insufficient_credits_response(billing))

    headers = await _zapcap_headers()

    # Captions are ZapCap's core function — confirmed live against their own
    # API validation that there is no way to suppress them (fontColor rejects
    # an alpha channel, styleOptions.top is hard-capped at 80 to keep captions
    # on-frame). So "captions off" means skipping ZapCap's render entirely —
    # zapcap_job_status recognizes render_type="no_captions" and runs the SAME
    # music/hook-text/brand-overlay chain a normal job gets after ZapCap
    # completes, just starting from the raw uploaded video instead of ZapCap's
    # captioned output. Cost: auto b-roll (ZapCap's transcription-driven
    # placement) isn't available for these — it needs a transcript that only
    # exists because ZapCap ran. Manual b-roll (upload + placement, in the
    # post-render cleanup step) still works regardless.
    captions_wanted = captions_enabled.lower() != "false"
    zapcap_video_id: Optional[str] = None
    zapcap_task_id: Optional[str] = None

    if captions_wanted:
        # Upload video URL to ZapCap → get videoId.
        # ZapCap fetches and validates the video from the URL before responding,
        # so large files can take well over 60s — use a 5-minute timeout here.
        async with httpx.AsyncClient(timeout=300) as client:
            r = await client.post(
                f"{_ZAPCAP_BASE}/videos/url",
                json={"url": video_url},
                headers=headers,
            )
            if r.status_code not in (200, 201):
                await refund_video_job(user_id, job_id, billing, reason="refund")
                raise HTTPException(status_code=502, detail=f"ZapCap upload failed: {r.text}")
            zapcap_video_id = r.json().get("videoId") or r.json().get("id")
            if not zapcap_video_id:
                await refund_video_job(user_id, job_id, billing, reason="refund")
                raise HTTPException(status_code=502, detail=f"ZapCap returned no videoId: {r.text}")

        # Build task payload with correct ZapCap field structure
        export_settings: dict = {}
        if output_mode == "transparent":
            export_settings["outputMode"] = "transparent"
            # ZapCap requires exportSettings.width/height whenever outputMode is
            # "transparent" (confirmed against the live API: without them it
            # 400s with "width and height are required when outputMode is
            # transparent", which the client only ever saw as an opaque 502).
            if probed_width and probed_height:
                export_settings["width"] = probed_width
                export_settings["height"] = probed_height
            else:
                # Never send a transparent task ZapCap will just reject — fail
                # loudly here with a clear reason instead of a second opaque 502.
                await refund_video_job(user_id, job_id, billing, reason="refund")
                raise HTTPException(
                    status_code=422,
                    detail="Could not read this video's dimensions, which are required for transparent output. Try a different file."
                )
        elif output_mode == "greenScreen":
            export_settings["greenScreen"] = True
        if quality != "standard":
            export_settings["quality"] = quality

        _CAPTION_RENDER_OPTIONS: dict = {
            "bold": {
                "styleOptions": {"fontUppercase": True, "fontWeight": 800, "stroke": "m", "fontShadow": "s"},
                "subsOptions": {"animation": False, "emphasizeKeywords": True, "displayWords": 3},
                "highlightOptions": {"randomColourOne": "#FFE600", "randomColourTwo": "#FF4136"},
            },
            "minimal": {
                "styleOptions": {"fontUppercase": False, "fontWeight": 400, "stroke": "none", "fontShadow": "none"},
                "subsOptions": {"animation": False, "emphasizeKeywords": False, "displayWords": 6},
            },
            "animated": {
                "styleOptions": {"fontUppercase": False, "fontWeight": 700, "stroke": "s"},
                "subsOptions": {"animation": True, "emphasizeKeywords": True, "displayWords": 4},
                "highlightOptions": {"randomColourOne": "#FF6B9D", "randomColourTwo": "#A855F7", "randomColourThree": "#06B6D4"},
            },
        }

        task_payload: dict = {
            "templateId": template_id,
            "language": language,
            "autoApprove": True,
        }
        if export_settings:
            task_payload["exportSettings"] = export_settings
        if caption_style in _CAPTION_RENDER_OPTIONS:
            task_payload["renderOptions"] = _CAPTION_RENDER_OPTIONS[caption_style]

        # Custom b-roll: upload clips to Cloudinary and spread them evenly across estimated duration.
        # customBrolls is mutually exclusive with brollPercent — don't set both.
        if custom_broll_clips:
            clip_urls = []
            for i, clip in enumerate(custom_broll_clips):
                clip_bytes = await clip.read()
                url = await _upload_to_cloudinary(clip_bytes, f"broll-preprod-{job_id}-{i}")
                clip_urls.append(url)
                print(f"[ZapCap/customBroll] uploaded clip {i} → {url[:60]}", flush=True)

            import json as _json_broll
            if custom_broll_placements:
                raw = _json_broll.loads(custom_broll_placements)
                custom_brolls = [
                    {
                        "startTime": round(float(p["startTime"]), 2),
                        "endTime": round(float(p["startTime"]) + float(p["duration"]), 2),
                        "url": clip_urls[int(p["clipIndex"])],
                    }
                    for p in raw
                    if int(p["clipIndex"]) < len(clip_urls)
                ]
                print(f"[ZapCap/customBroll] {len(custom_brolls)} clips from explicit placements", flush=True)
            else:
                clip_duration = 4.0
                n = len(clip_urls)
                spread = custom_broll_estimated_duration / (n + 1)
                custom_brolls = [
                    {"startTime": round(spread * (i + 1), 2), "endTime": round(spread * (i + 1) + clip_duration, 2), "url": clip_urls[i]}
                    for i in range(n)
                ]
                custom_brolls = [c for c in custom_brolls if c["startTime"] < custom_broll_estimated_duration]
                for c in custom_brolls:
                    c["endTime"] = min(c["endTime"], custom_broll_estimated_duration)
                print(f"[ZapCap/customBroll] {len(custom_brolls)} clips auto-spread over ~{custom_broll_estimated_duration}s", flush=True)
            custom_brolls.sort(key=lambda c: c["startTime"])
            task_payload["transcribeSettings"] = {"broll": {"customBrolls": custom_brolls}}
        elif enable_broll.lower() == "true":
            task_payload["transcribeSettings"] = {"broll": {"brollPercent": 50}}

        # Submit task → get taskId
        async with httpx.AsyncClient(timeout=60) as client:
            r = await client.post(
                f"{_ZAPCAP_BASE}/videos/{zapcap_video_id}/task",
                json=task_payload,
                headers=headers,
            )
            if r.status_code not in (200, 201):
                await refund_video_job(user_id, job_id, billing, reason="refund")
                raise HTTPException(status_code=502, detail=f"ZapCap task failed: {r.text}")
            zapcap_task_id = r.json().get("taskId") or r.json().get("id")
            if not zapcap_task_id:
                await refund_video_job(user_id, job_id, billing, reason="refund")
                raise HTTPException(status_code=502, detail=f"ZapCap returned no taskId: {r.text}")
    else:
        if enable_broll.lower() == "true" or custom_broll_clips:
            print(f"[ZapCap] captions_enabled=false — skipping auto/custom b-roll for job {job_id} (needs ZapCap's transcription, which didn't run)", flush=True)

    # Handle optional background music — either a user-uploaded MP3, or an
    # AI-picked track chosen by mapping the video's purpose to a mood.
    music_url: Optional[str] = None
    if enable_music.lower() == "true" and custom_music:
        music_bytes = await custom_music.read()
        music_url = await _upload_audio_to_cloudinary(music_bytes, f"zapcap-{job_id}")
        print(f"[ZapCap] music uploaded → {music_url[:60]}", flush=True)
    elif enable_music.lower() == "true" and music_source.lower() == "auto":
        import random as _music_random
        from app.agents.social_media_manager.services.video_production_service import _pick_music_url
        # A single fixed mood per purpose meant every "auto" pick for the same
        # purpose landed in the same ~3-track pool (or, for "announce", a mood
        # with only 1 track) — repeated renders sounded like the same track
        # kept getting picked. Pool a couple of compatible moods per purpose
        # and pick randomly between them first, so there's a wider spread of
        # tracks before _pick_music_url's own random choice within the mood.
        _PURPOSE_TO_MOODS = {
            "sell": ["upbeat", "electronic"],
            "teach": ["chill", "acoustic"],
            "announce": ["cinematic", "electronic"],
            "general": ["acoustic", "chill"],
        }
        mood_pool = _PURPOSE_TO_MOODS.get(purpose.lower(), ["acoustic", "chill"])
        mood = _music_random.choice(mood_pool)
        music_url = _pick_music_url(mood)
        print(f"[ZapCap] AI-picked music for purpose={purpose} mood={mood} → {(music_url or '')[:60]}", flush=True)

    # Brand overlay — resolve logo/contact NOW from data already on file (never
    # asked for fresh). Resolved once at submit time and stored on the job doc
    # so the completion branch below doesn't need to re-fetch brand context.
    brand_overlay_logo_url = brand_overlay_contact_text = None
    brand_overlay_name = ""
    brand_overlay_color = "#CD1B78"
    brand_overlay_logo_size = "small"
    if enable_brand_overlay.lower() == "true":
        resolved = await _resolve_brand_overlay_context(
            user_id, db, ctx, contact_source, custom_contact_text
        )
        brand_overlay_logo_url = resolved["logo_url"]
        brand_overlay_contact_text = resolved["contact_text"]
        brand_overlay_name = resolved["brand_name"]
        brand_overlay_color = resolved["brand_color"]
        brand_overlay_logo_size = resolved["logo_size"]

    # Persist job
    await db["zapcap_jobs"].insert_one({
        "job_id": job_id,
        "user_id": user_id,
        "render_type": "no_captions" if not captions_wanted else None,
        "captions_enabled": captions_wanted,
        "zapcap_video_id": zapcap_video_id,
        "zapcap_task_id": zapcap_task_id,
        "template_id": template_id,
        "language": language,
        "output_mode": output_mode,
        "quality": quality,
        "enable_broll": enable_broll.lower() == "true" or bool(custom_broll_clips),
        "has_custom_broll": bool(custom_broll_clips),
        "caption_style": caption_style,
        "music_url": music_url,
        "mute_original_audio": mute_original_audio.lower() == "true",
        "hook_text_enabled": enable_hook_text.lower() == "true",
        "custom_hook_text": custom_hook_text.strip() or None,
        "hook_text_color": hook_text_color or "#ffffff",
        "brand_overlay_enabled": enable_brand_overlay.lower() == "true",
        "brand_overlay_logo_url": brand_overlay_logo_url,
        "brand_overlay_contact_text": brand_overlay_contact_text,
        "brand_overlay_name": brand_overlay_name,
        "brand_overlay_color": brand_overlay_color,
        "brand_overlay_logo_size": brand_overlay_logo_size,
        "logo_position": logo_position,
        "logo_timing": logo_timing,
        "contact_position": contact_position,
        "contact_timing": contact_timing,
        "video_url": video_url,
        "video_width": probed_width or None,
        "video_height": probed_height or None,
        "status": "pending",
        "created_at": now,
        "billing_duration_seconds": billing["duration_seconds"],
        "billing_billable_minutes": billing["billable_minutes"],
        "billing_credits_charged": billing["credits_charged"],
        "billing_is_trial": billing["is_trial"],
        "billing_status": "charged",
    })

    print(f"[ZapCap] job {job_id} submitted  video_id={zapcap_video_id}  task_id={zapcap_task_id}  music={'yes' if music_url else 'no'}", flush=True)
    return UriResponse.get_single_data_response(
        "zapcap_job",
        {
            "job_id": job_id,
            "billing": {
                "duration_seconds": billing["duration_seconds"],
                "billable_minutes": billing["billable_minutes"],
                "credits_charged": billing["credits_charged"],
                "is_trial": billing["is_trial"],
            },
        },
    )


# ── Voiceover (Ask Jane Video — MVP, no semantic shot-alignment yet) ──────────────

@router.post("/video-voiceover/script")
async def video_voiceover_script(
    source_url: str = Form(""),
    purpose: str = Form("general"),
    user_note: str = Form(""),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
    ctx: dict = Depends(get_active_brand_context),
):
    """Suggest a voiceover script grounded in the video's own transcript (if any),
    the plan's purpose, and brand voice — a suggestion the user can freely ignore
    (spec §4.4), never a requirement."""
    from ..services.voiceover_service import generate_voiceover_script

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    active_brand_id = ctx["brand_id"]
    profile_result = await BrandProfileService.get(user_id, db, brand_id=active_brand_id)
    profile_data = (profile_result.get("responseData") or {}) if profile_result.get("status") else {}
    brand_context = BrandProfileService.to_brand_context(profile_data)

    # Best-effort: if this video already has a transcript on file from an earlier
    # ZapCap render (source_url points at a completed zapcap_jobs.output_url), use
    # it to ground the script in what's already being said/shown.
    transcript_text = ""
    if source_url:
        existing = await db["zapcap_jobs"].find_one(
            {"output_url": source_url}, sort=[("created_at", -1)]
        )
        if existing and existing.get("transcript_words"):
            transcript_text = " ".join(w.get("text", "") for w in existing["transcript_words"]).strip()

    script = await generate_voiceover_script(transcript_text, purpose, brand_context, user_note)
    return UriResponse.get_single_data_response("voiceover_script", {"script": script or ""})


@router.post("/video-voiceover/produce")
async def video_voiceover_produce(
    source_url: str = Form(...),
    voiceover_audio: UploadFile = File(...),
    keep_original_audio: str = Form("false"),
    template_id: str = Form("beast"),
    caption_style: str = Form("bold"),
    enable_broll: str = Form("false"),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(JWTBearer()),
    ctx: dict = Depends(get_active_brand_context),
):
    """Clean the recorded voiceover (cut filler/false-starts with crossfades), mix
    it in as the video's primary audio track, then hand the result to the EXISTING
    zapcap_produce path as its source_url — ZapCap re-transcribes and captions
    whatever audio it's given, so caption regeneration (spec §8) needs no new code
    here at all."""
    import uuid
    from ..services.voiceover_service import (
        clean_voiceover_audio,
        mix_voiceover_as_primary_audio,
        upload_voiceover_audio,
    )

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    raw_audio = await voiceover_audio.read()
    cleaned_audio, cleaned_transcript = await clean_voiceover_audio(raw_audio)

    mixed_url = await mix_voiceover_as_primary_audio(
        video_url=source_url,
        voiceover_audio=cleaned_audio,
        keep_original_audio=keep_original_audio.lower() == "true",
    )
    if not mixed_url:
        raise HTTPException(status_code=502, detail="Could not mix the voiceover into your video — please try again.")

    voice_job_id = uuid.uuid4().hex
    voiceover_audio_url = await upload_voiceover_audio(cleaned_audio, voice_job_id)

    # Hand off to the existing, already-billed, already-polled ZapCap pipeline —
    # same call handleRender already makes from the frontend, just with the
    # voice-mixed video as the source instead of the raw stitched one.
    result = await zapcap_produce(
        video=None,
        source_url=mixed_url,
        template_id=template_id,
        language="en",
        output_mode="composited",
        quality="standard",
        enable_broll=enable_broll,
        enable_music="false",
        enable_hook_text="false",
        custom_hook_text="",
        hook_text_color="#ffffff",
        caption_style=caption_style,
        custom_music=None,
        music_source="upload",
        mute_original_audio="false",
        purpose="general",
        custom_broll_clips=[],
        custom_broll_placements=None,
        custom_broll_estimated_duration=60.0,
        # zapcap_produce's Form(...) defaults only resolve when FastAPI itself
        # handles the HTTP request — called directly like this, any omitted
        # param stays the raw Form sentinel object (not a string), so every
        # param it touches with e.g. .lower() must be passed explicitly.
        enable_brand_overlay="false",
        logo_position="bottom_right",
        logo_timing="whole",
        contact_source="none",
        custom_contact_text="",
        contact_position="bottom_center",
        contact_timing="end",
        db=db,
        token=token,
        ctx=ctx,
    )
    if not isinstance(result, dict):
        # zapcap_produce returns a plain JSONResponse (not a dict) for its own
        # error paths (e.g. insufficient credits, undetectable duration) — pass
        # that straight through rather than treating it as a success payload.
        return result
    job_id = (result.get("responseData") or {}).get("job_id")
    if job_id:
        await db["zapcap_jobs"].update_one(
            {"job_id": job_id},
            {"$set": {
                "voiceover_audio_url": voiceover_audio_url,
                "voiceover_transcript": cleaned_transcript,
                "keep_original_audio": keep_original_audio.lower() == "true",
            }},
        )
    return result


@router.get("/zapcap-job/{job_id}")
async def zapcap_job_status(
    job_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    import httpx
    from app.services.VideoBillingService import refund_video_job, VideoBillingResult

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    job = await db["zapcap_jobs"].find_one({"job_id": job_id, "user_id": user_id})  # owner only
    if not job:
        raise HTTPException(status_code=404, detail="ZapCap job not found")

    async def _refund_if_not_yet_refunded() -> None:
        """Video Editing Billing PRD FR-10: refund when ZapCap's (or, for
        custom-broll, Shotstack's) own async processing fails, not just when
        the initial submit call fails. Atomic claim on billing_status so a
        repeat poll (or a race between two polls) can't double-refund."""
        claimed = await db["zapcap_jobs"].find_one_and_update(
            {"job_id": job_id, "billing_status": "charged"},
            {"$set": {"billing_status": "refunded"}},
        )
        if claimed:
            await refund_video_job(
                user_id, job_id,
                VideoBillingResult(
                    success=True,
                    is_trial=claimed["billing_is_trial"],
                    duration_seconds=claimed["billing_duration_seconds"],
                    billable_minutes=claimed["billing_billable_minutes"],
                    credits_charged=claimed["billing_credits_charged"],
                    credits_remaining=None,
                    error=None,
                ),
                reason="refund",
            )

    # Return cached result if already complete
    if job.get("final_output_url"):
        return UriResponse.get_single_data_response("zapcap_job", {
            "status": "completed",
            "output_url": job["final_output_url"],
            "failure_reason": None,
        })

    # ── Custom b-roll jobs: poll Shotstack instead of ZapCap ─────────────────
    if job.get("render_type") == "custom_broll":
        from app.agents.social_media_manager.services.video_production_service import (
            ShotstackProvider,
            _upload_to_cloudinary as _zc_upload_broll,
        )
        import httpx as _httpx_broll
        shotstack = ShotstackProvider()
        render_id = job.get("shotstack_render_id", "")
        ss_status, ss_url = await shotstack.get_render(render_id)
        print(f"[CustomBroll] poll job={job_id} render={render_id} status={ss_status}", flush=True)
        # Map Shotstack statuses to the ZapCap-compatible statuses the frontend understands
        status_map = {"queued": "pending", "fetching": "transcribing", "rendering": "rendering", "saving": "rendering", "done": "completed", "failed": "failed"}
        mapped = status_map.get(ss_status, "pending")
        if mapped == "completed" and ss_url:
            # Upload to Cloudinary for a permanent URL
            try:
                async with _httpx_broll.AsyncClient(timeout=120, follow_redirects=True) as _cl:
                    _r = await _cl.get(ss_url)
                if _r.status_code == 200:
                    import uuid as _uuid_broll
                    cdn_url = await _zc_upload_broll(_r.content, f"broll-output-{_uuid_broll.uuid4().hex[:12]}")
                    await db["zapcap_jobs"].update_one({"job_id": job_id}, {"$set": {"final_output_url": cdn_url, "status": "completed"}})
                    ss_url = cdn_url
            except Exception as _e:
                print(f"[CustomBroll] Cloudinary upload failed: {_e}", flush=True)
        elif mapped == "failed":
            await db["zapcap_jobs"].update_one({"job_id": job_id}, {"$set": {"status": "failed"}})
            await _refund_if_not_yet_refunded()
        return UriResponse.get_single_data_response("zapcap_job", {
            "status": mapped,
            "output_url": ss_url or None,
            "failure_reason": "Shotstack render failed" if mapped == "failed" else None,
        })

    # ── No-captions jobs: no ZapCap task ever ran (captions can't be turned
    # off on ZapCap's side — confirmed live, see zapcap_produce). Run the same
    # music/hook-text/brand-overlay chain a normal job gets post-ZapCap, just
    # starting from the raw uploaded video. Everything here is our own
    # ffmpeg-based compositing, so it finishes synchronously on this one poll
    # instead of needing further status checks.
    if job.get("render_type") == "no_captions":
        output_url = job["video_url"]

        if job.get("music_url"):
            print(f"[NoCaptions] mixing music into job {job_id}", flush=True)
            mixed_url = await _mix_music_into_video(
                output_url, job["music_url"], mute_original=bool(job.get("mute_original_audio"))
            )
            if mixed_url:
                output_url = mixed_url
                print(f"[NoCaptions] music mixed → {mixed_url[:60]}", flush=True)
            else:
                print(f"[NoCaptions] music mix failed — keeping video without music", flush=True)

        # Hook text: only from user-provided text — there's no ZapCap
        # transcript to auto-generate one from (that requires ZapCap's own
        # transcription, which never ran for a no-captions job).
        if job.get("hook_text_enabled") and job.get("custom_hook_text"):
            try:
                hook_text = job["custom_hook_text"]
                print(f"[NoCaptions/HookText] using user-provided text for job {job_id}: '{hook_text}'", flush=True)
                overlaid_url = await _add_hook_text_overlay(
                    output_url, hook_text, job.get("video_width"), color=job.get("hook_text_color") or "#ffffff"
                )
                if overlaid_url:
                    output_url = overlaid_url
                    await db["zapcap_jobs"].update_one({"job_id": job_id}, {"$set": {"hook_text": hook_text}})
                    print(f"[NoCaptions/HookText] applied → {overlaid_url[:60]}", flush=True)
                else:
                    print(f"[NoCaptions/HookText] overlay failed — keeping video without hook text", flush=True)
            except Exception as _e:
                print(f"[NoCaptions/HookText] error: {_e}", flush=True)
        elif job.get("hook_text_enabled"):
            print(f"[NoCaptions/HookText] enabled but no custom_hook_text — skipping (no transcript available to auto-generate from)", flush=True)

        if job.get("brand_overlay_enabled"):
            try:
                await db["zapcap_jobs"].update_one({"job_id": job_id}, {"$set": {"pre_overlay_output_url": output_url}})
                overlaid_url = await _add_brand_overlay(
                    output_url,
                    job.get("brand_overlay_logo_url"),
                    job.get("logo_position") or "bottom_right",
                    job.get("logo_timing") or "whole",
                    job.get("brand_overlay_contact_text"),
                    job.get("contact_position") or "bottom_center",
                    job.get("contact_timing") or "end",
                    brand_name=job.get("brand_overlay_name") or "",
                    brand_color=job.get("brand_overlay_color") or "#CD1B78",
                    video_width=job.get("video_width"),
                    logo_size=job.get("brand_overlay_logo_size") or "small",
                )
                if overlaid_url:
                    output_url = overlaid_url
                    print(f"[NoCaptions/BrandOverlay] applied → {overlaid_url[:60]}", flush=True)
                else:
                    print(f"[NoCaptions/BrandOverlay] overlay failed or nothing to burn — keeping video as-is", flush=True)
            except Exception as _e:
                print(f"[NoCaptions/BrandOverlay] error: {_e}", flush=True)

        final_url = output_url
        await db["zapcap_jobs"].update_one(
            {"job_id": job_id},
            {"$set": {"status": "completed", "output_url": final_url, "final_output_url": final_url}},
        )
        print(f"[NoCaptions] job {job_id} complete → {final_url[:60]}", flush=True)
        return UriResponse.get_single_data_response("zapcap_job", {
            "status": "completed",
            "output_url": final_url,
            "failure_reason": None,
        })

    headers = await _zapcap_headers()
    zapcap_video_id = job["zapcap_video_id"]
    zapcap_task_id = job["zapcap_task_id"]

    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(
            f"{_ZAPCAP_BASE}/videos/{zapcap_video_id}/task/{zapcap_task_id}",
            headers=headers,
        )

    if r.status_code != 200:
        raise HTTPException(status_code=502, detail=f"ZapCap poll failed: {r.text}")

    data = r.json()
    status = data.get("status", "pending")
    output_url = data.get("downloadUrl") or data.get("outputUrl") or data.get("url")
    failure_reason = data.get("failureReason") or data.get("error")

    print(f"[ZapCap] poll job={job_id}  status={status}  url={'yes' if output_url else 'no'}", flush=True)

    # When transcription is done and waiting for approval, apply pending edits then approve (once only)
    if status == "transcriptionCompleted" and not job.get("approved"):
        pending_edits = job.get("pending_transcript_edits", [])
        if pending_edits:
            stored_words: list = job.get("transcript_words") or []
            # Fetch fresh transcript words if not cached
            if not stored_words:
                async with httpx.AsyncClient(timeout=30) as client:
                    tr = await client.get(
                        f"{_ZAPCAP_BASE}/videos/{zapcap_video_id}/task/{zapcap_task_id}/transcript",
                        headers=headers,
                    )
                if tr.status_code == 200:
                    stored_words = tr.json() if isinstance(tr.json(), list) else []
                    for i, w in enumerate(stored_words):
                        if "id" not in w:
                            w["id"] = str(i)
            edit_map = {e["id"]: e["text"] for e in pending_edits if "id" in e and "text" in e}
            updated_words = []
            for w in stored_words:
                word_copy = {k: v for k, v in w.items() if k != "id"}
                if w.get("id") in edit_map:
                    word_copy["text"] = edit_map[w["id"]]
                updated_words.append(word_copy)
            if updated_words:
                async with httpx.AsyncClient(timeout=30) as client:
                    put_r = await client.put(
                        f"{_ZAPCAP_BASE}/videos/{zapcap_video_id}/task/{zapcap_task_id}/transcript",
                        json=updated_words,
                        headers=headers,
                    )
                print(f"[ZapCap] auto PUT transcript: {put_r.status_code} words={len(updated_words)} edits={len(pending_edits)}", flush=True)
                if put_r.status_code in (200, 201, 204):
                    # Re-index synthetic ids and persist updated words so editor shows correct text
                    for i, w in enumerate(updated_words):
                        w["id"] = str(i)
                    await db["zapcap_jobs"].update_one(
                        {"job_id": job_id},
                        {"$set": {"transcript_words": updated_words}},
                    )

        async with httpx.AsyncClient(timeout=30) as client:
            apr = await client.post(
                f"{_ZAPCAP_BASE}/videos/{zapcap_video_id}/task/{zapcap_task_id}/approve-transcript",
                headers=headers,
            )
        print(f"[ZapCap] approve-transcript: {apr.status_code}", flush=True)
        await db["zapcap_jobs"].update_one(
            {"job_id": job_id},
            {"$set": {"status": "rendering", "approved": True}, "$unset": {"pending_transcript_edits": ""}},
        )
        # Return rendering so frontend keeps polling
        return UriResponse.get_single_data_response("zapcap_job", {
            "status": "rendering",
            "output_url": None,
            "failure_reason": None,
        })

    await db["zapcap_jobs"].update_one(
        {"job_id": job_id},
        {"$set": {"status": status, "output_url": output_url}},
    )

    if status == "failed":
        await _refund_if_not_yet_refunded()

    # When complete, always get a permanent Cloudinary URL
    if status == "completed" and output_url:
        from app.agents.social_media_manager.services.video_production_service import (
            _upload_to_cloudinary as _zc_upload,
            _upload_audio_to_cloudinary as _zc_upload_audio,
        )
        import uuid as _uuid2

        if job.get("music_url"):
            print(f"[ZapCapMusic] mixing music into job {job_id}", flush=True)
            mixed_url = await _mix_music_into_video(
                output_url, job["music_url"], mute_original=bool(job.get("mute_original_audio"))
            )
            if mixed_url:
                await db["zapcap_jobs"].update_one(
                    {"job_id": job_id},
                    {"$set": {"final_output_url": mixed_url}},
                )
                output_url = mixed_url
                print(f"[ZapCapMusic] done → {mixed_url[:60]}", flush=True)
            else:
                print(f"[ZapCapMusic] mix failed — uploading raw video to Cloudinary", flush=True)
                try:
                    async with httpx.AsyncClient(timeout=120, follow_redirects=True) as client:
                        r2 = await client.get(output_url)
                    if r2.status_code == 200:
                        cdn_url = await _zc_upload(r2.content, f"zapcap-output-{_uuid2.uuid4().hex[:12]}")
                        await db["zapcap_jobs"].update_one(
                            {"job_id": job_id}, {"$set": {"final_output_url": cdn_url}}
                        )
                        output_url = cdn_url
                except Exception as _e:
                    print(f"[ZapCap] fallback Cloudinary upload failed: {_e}", flush=True)
        else:
            # No music — upload to Cloudinary for a permanent URL
            print(f"[ZapCap] uploading output to Cloudinary for job {job_id}", flush=True)
            try:
                async with httpx.AsyncClient(timeout=120, follow_redirects=True) as client:
                    r2 = await client.get(output_url)
                if r2.status_code == 200:
                    cdn_url = await _zc_upload(r2.content, f"zapcap-output-{_uuid2.uuid4().hex[:12]}")
                    await db["zapcap_jobs"].update_one(
                        {"job_id": job_id}, {"$set": {"final_output_url": cdn_url}}
                    )
                    output_url = cdn_url
                    print(f"[ZapCap] uploaded → {cdn_url[:60]}", flush=True)
            except Exception as _e:
                print(f"[ZapCap] Cloudinary upload failed: {_e}", flush=True)

        # Hook text: generate from the transcript (only available now that ZapCap has
        # finished) and burn it into the first 2.5s. Chained after music so it operates
        # on whichever URL is current at this point. Best-effort — never blocks the render.
        if job.get("hook_text_enabled"):
            try:
                hook_text = job.get("custom_hook_text")
                if hook_text:
                    print(f"[HookText] using user-provided text for job {job_id}: '{hook_text}'", flush=True)
                else:
                    print(f"[HookText] generating for job {job_id}", flush=True)
                    stored_words = job.get("transcript_words") or []
                    if not stored_words:
                        async with httpx.AsyncClient(timeout=30) as client:
                            tr = await client.get(
                                f"{_ZAPCAP_BASE}/videos/{zapcap_video_id}/task/{zapcap_task_id}/transcript",
                                headers=headers,
                            )
                        if tr.status_code == 200:
                            stored_words = tr.json() if isinstance(tr.json(), list) else []
                    transcript_text = " ".join(w.get("text", "") for w in stored_words).strip()

                    from app.agents.social_media_manager.services.video_production_service import _generate_hook_text
                    hook_text = await _generate_hook_text(transcript_text)

                if hook_text:
                    overlaid_url = await _add_hook_text_overlay(
                        output_url, hook_text, job.get("video_width"), color=job.get("hook_text_color") or "#ffffff"
                    )
                    if overlaid_url:
                        await db["zapcap_jobs"].update_one(
                            {"job_id": job_id},
                            {"$set": {"final_output_url": overlaid_url, "hook_text": hook_text}},
                        )
                        output_url = overlaid_url
                        print(f"[HookText] applied '{hook_text}' → {overlaid_url[:60]}", flush=True)
                    else:
                        print(f"[HookText] overlay failed — keeping video without hook text", flush=True)
                else:
                    print(f"[HookText] no transcript or generation failed — skipping overlay", flush=True)
            except Exception as _e:
                print(f"[HookText] error: {_e}", flush=True)

        # Brand overlay: logo + contact line. Chained last so it composites on
        # top of whatever music/hook-text already produced. The URL going IN
        # here is stored as pre_overlay_output_url — a later position/timing
        # adjustment (POST /video-brand-overlay/adjust) recomposites from this
        # clean base instead of stacking a second overlay on the first.
        if job.get("brand_overlay_enabled"):
            try:
                await db["zapcap_jobs"].update_one(
                    {"job_id": job_id}, {"$set": {"pre_overlay_output_url": output_url}}
                )
                overlaid_url = await _add_brand_overlay(
                    output_url,
                    job.get("brand_overlay_logo_url"),
                    job.get("logo_position") or "bottom_right",
                    job.get("logo_timing") or "whole",
                    job.get("brand_overlay_contact_text"),
                    job.get("contact_position") or "bottom_center",
                    job.get("contact_timing") or "end",
                    brand_name=job.get("brand_overlay_name") or "",
                    brand_color=job.get("brand_overlay_color") or "#CD1B78",
                    video_width=job.get("video_width"),
                    logo_size=job.get("brand_overlay_logo_size") or "small",
                )
                if overlaid_url:
                    await db["zapcap_jobs"].update_one(
                        {"job_id": job_id}, {"$set": {"final_output_url": overlaid_url}}
                    )
                    output_url = overlaid_url
                    print(f"[BrandOverlay] applied → {overlaid_url[:60]}", flush=True)
                else:
                    print(f"[BrandOverlay] overlay failed or nothing to burn — keeping video as-is", flush=True)
            except Exception as _e:
                print(f"[BrandOverlay] error: {_e}", flush=True)

    return UriResponse.get_single_data_response("zapcap_job", {
        "status": status,
        "output_url": output_url,
        "failure_reason": failure_reason,
    })


@router.get("/zapcap-job/{job_id}/transcript")
async def zapcap_job_transcript(
    job_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    import httpx

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    job = await db["zapcap_jobs"].find_one({"job_id": job_id, "user_id": user_id})  # owner only
    if not job:
        raise HTTPException(status_code=404, detail="ZapCap job not found")

    # Use cached words from DB if available
    cached_words = job.get("transcript_words")
    if cached_words:
        print(f"[ZapCap] transcript from DB cache job={job_id} words={len(cached_words)}", flush=True)
        return UriResponse.get_single_data_response("zapcap_transcript", {"words": cached_words})

    headers = await _zapcap_headers()
    zapcap_video_id = job["zapcap_video_id"]
    zapcap_task_id = job.get("zapcap_task_id")

    if not zapcap_task_id:
        return UriResponse.get_single_data_response("zapcap_transcript", {"words": []})

    # Dedicated transcript endpoint returns a JSON array of word objects
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(
            f"{_ZAPCAP_BASE}/videos/{zapcap_video_id}/task/{zapcap_task_id}/transcript",
            headers=headers,
        )

    if r.status_code != 200:
        raise HTTPException(status_code=502, detail=f"ZapCap transcript fetch failed: {r.text}")

    words = r.json()  # array of {text, type, confidence, start_time, end_time, ...}
    if not isinstance(words, list):
        words = []

    # Inject a stable id (index-based) so the frontend can key edits
    for i, w in enumerate(words):
        if "id" not in w:
            w["id"] = str(i)

    print(f"[ZapCap] transcript fetched job={job_id} words={len(words)}", flush=True)

    if words:
        await db["zapcap_jobs"].update_one({"job_id": job_id}, {"$set": {"transcript_words": words}})

    return UriResponse.get_single_data_response("zapcap_transcript", {"words": words})


@router.post("/zapcap-job/{job_id}/rerender")
async def zapcap_job_rerender(
    job_id: str,
    body: dict,
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    import uuid as _uuid2
    import httpx
    from datetime import datetime, timezone
    from app.agents.social_media_manager.services.multi_clip_service import _probe_clip

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    job = await db["zapcap_jobs"].find_one({"job_id": job_id, "user_id": user_id})  # owner only
    if not job:
        raise HTTPException(status_code=404, detail="ZapCap job not found")
    if job.get("render_type") == "no_captions":
        # This job never ran through ZapCap (captions were off, so we skipped
        # it entirely) — there's no ZapCap task to rerender word edits or
        # b-roll against. B-roll placement needs ZapCap's transcription.
        raise HTTPException(
            status_code=422,
            detail="This render has captions off, so there's no transcript to edit or b-roll to auto-place. Turn captions on and re-render to use word edits or auto b-roll."
        )

    headers = await _zapcap_headers()
    zapcap_video_id = job["zapcap_video_id"]
    old_task_id = job.get("zapcap_task_id")
    template_id = body.get("template_id") or job.get("template_id", "beast")
    word_edits: list = body.get("word_edits", [])  # [{id, text}]

    output_mode = job.get("output_mode", "composited")
    quality = job.get("quality", "standard")

    # Build export settings
    export_settings: dict = {}
    if output_mode == "transparent":
        export_settings["outputMode"] = "transparent"
        # Same ZapCap requirement as the initial produce call: transparent
        # output needs width/height. Reuse what was probed at job creation;
        # older job records (created before this field existed) fall back
        # to re-probing the stored video_url.
        width, height = job.get("video_width"), job.get("video_height")
        if not (width and height) and job.get("video_url"):
            probe = await _probe_clip(job["video_url"])
            width, height = probe.get("width", 0), probe.get("height", 0)
        if width and height:
            export_settings["width"] = width
            export_settings["height"] = height
        else:
            raise HTTPException(
                status_code=422,
                detail="Could not determine this video's dimensions, which are required for transparent output."
            )
    elif output_mode == "greenScreen":
        export_settings["greenScreen"] = True
    if quality != "standard":
        export_settings["quality"] = quality

    # Caller can explicitly toggle b-roll on/off; fall back to the original job's setting
    enable_broll_override = body.get("enable_broll")
    use_broll = enable_broll_override if enable_broll_override is not None else job.get("enable_broll", False)

    task_payload: dict = {
        "templateId": template_id,
        "language": job.get("language", "en"),
        # autoApprove: False so the poll handler can apply caption edits before rendering
        "autoApprove": False if word_edits else True,
    }
    if export_settings:
        task_payload["exportSettings"] = export_settings
    if use_broll:
        task_payload["transcribeSettings"] = {"broll": {"brollPercent": 50}}
    _CAPTION_RENDER_OPTIONS_RR: dict = {
        "bold": {
            "styleOptions": {"fontUppercase": True, "fontWeight": 800, "stroke": "m", "fontShadow": "s"},
            "subsOptions": {"animation": False, "emphasizeKeywords": True, "displayWords": 3},
            "highlightOptions": {"randomColourOne": "#FFE600", "randomColourTwo": "#FF4136"},
        },
        "minimal": {
            "styleOptions": {"fontUppercase": False, "fontWeight": 400, "stroke": "none", "fontShadow": "none"},
            "subsOptions": {"animation": False, "emphasizeKeywords": False, "displayWords": 6},
        },
        "animated": {
            "styleOptions": {"fontUppercase": False, "fontWeight": 700, "stroke": "s"},
            "subsOptions": {"animation": True, "emphasizeKeywords": True, "displayWords": 4},
            "highlightOptions": {"randomColourOne": "#FF6B9D", "randomColourTwo": "#A855F7", "randomColourThree": "#06B6D4"},
        },
    }
    caption_style_rr = body.get("caption_style") or job.get("caption_style", "bold")
    if caption_style_rr in _CAPTION_RENDER_OPTIONS_RR:
        task_payload["renderOptions"] = _CAPTION_RENDER_OPTIONS_RR[caption_style_rr]

    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(
            f"{_ZAPCAP_BASE}/videos/{zapcap_video_id}/task",
            json=task_payload,
            headers=headers,
        )
        if r.status_code not in (200, 201):
            raise HTTPException(status_code=502, detail=f"ZapCap rerender task failed: {r.text}")
        zapcap_task_id = r.json().get("taskId") or r.json().get("id")
        if not zapcap_task_id:
            raise HTTPException(status_code=502, detail=f"ZapCap returned no taskId on rerender: {r.text}")

    new_job_id = _uuid2.uuid4().hex
    now = datetime.now(timezone.utc).isoformat()
    new_doc: dict = {
        "job_id": new_job_id,
        "user_id": user_id,
        "zapcap_video_id": zapcap_video_id,
        "zapcap_task_id": zapcap_task_id,
        "template_id": template_id,
        "language": job.get("language", "en"),
        "output_mode": output_mode,
        "quality": quality,
        "enable_broll": use_broll,
        "music_url": job.get("music_url"),
        "video_url": job.get("video_url"),
        "status": "pending",
        "created_at": now,
    }
    if word_edits:
        # Store edits + original transcript so poll handler can apply them at transcriptionCompleted
        new_doc["pending_transcript_edits"] = word_edits
        new_doc["transcript_words"] = job.get("transcript_words", [])

    await db["zapcap_jobs"].insert_one(new_doc)
    mode = "caption edits" if word_edits else "new template"
    broll_mode = "broll=on" if use_broll else "broll=off"
    print(f"[ZapCap] rerender ({mode}, {broll_mode}) job={new_job_id} video={zapcap_video_id} task={zapcap_task_id} edits={len(word_edits)}", flush=True)
    return UriResponse.get_single_data_response("zapcap_rerender", {"job_id": new_job_id})


@router.post("/zapcap-job/{job_id}/custom-broll")
async def zapcap_job_custom_broll(
    job_id: str,
    clips: List[UploadFile] = File(...),
    placements: str = Form(...),   # JSON: [{"clip_index": 0, "start_time": 3.5, "end_time": 7.5}]
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
    token: dict = Depends(flexible_token),
):
    """
    Re-render the ZapCap job with user-supplied b-roll clips at specified timestamps.
    Uses ZapCap's native customBrolls API (transcribeSettings.broll.customBrolls) — no Shotstack.
    Clips are uploaded to Cloudinary first so ZapCap can fetch them via public URL.
    Returns a new job_id that polls via the standard GET /zapcap-job/{job_id} path.
    """
    import uuid as _uuid3
    import json as _json
    import re
    import httpx as _httpx_cb
    from datetime import datetime, timezone
    from app.agents.social_media_manager.services.video_production_service import (
        _upload_to_cloudinary as _upload_broll_clip,
    )

    user_id = _get_user_id(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    job = await db["zapcap_jobs"].find_one({"job_id": job_id, "user_id": user_id})  # owner only
    if not job:
        raise HTTPException(status_code=404, detail="ZapCap job not found")

    zapcap_video_id = job.get("zapcap_video_id")
    if not zapcap_video_id:
        raise HTTPException(status_code=422, detail="Original ZapCap video ID not found — re-render required.")

    try:
        placement_list: list = _json.loads(placements)
    except Exception:
        raise HTTPException(status_code=400, detail="placements must be valid JSON")

    if not placement_list:
        raise HTTPException(status_code=400, detail="No placements provided")

    # Videos upload straight to Cloudinary as before. Images have no timeline
    # of their own — a b-roll slot needs something to actually play for its
    # startTime→endTime window — so those are converted to a silent held-image
    # video per placement (deferred until the placement loop below, since the
    # duration comes from the placement, not the file).
    _IMAGE_TYPES = {"image/jpeg", "image/jpg", "image/png", "image/webp"}
    clip_urls: list[Optional[str]] = []
    clip_bytes_list: list[bytes] = []
    clip_is_image: list[bool] = []
    for i, clip_file in enumerate(clips):
        clip_bytes = await clip_file.read()
        is_image = (clip_file.content_type in _IMAGE_TYPES) or bool(
            re.search(r"\.(jpe?g|png|webp)$", clip_file.filename or "", re.IGNORECASE)
        )
        clip_bytes_list.append(clip_bytes)
        clip_is_image.append(is_image)
        if is_image:
            clip_urls.append(None)  # resolved per-placement below
        else:
            clip_urls.append(await _upload_broll_clip(clip_bytes, f"broll-custom-{job_id}-{i}"))

    if not clip_urls:
        raise HTTPException(status_code=400, detail="No clips provided")

    # Map placements to ZapCap CustomBrollDto format
    # ZapCap constraint: overlapping brolls are not allowed; sort by startTime
    _image_video_cache: dict[tuple[int, float], Optional[str]] = {}
    custom_brolls = []
    for p in sorted(placement_list, key=lambda x: float(x.get("start_time", 0))):
        idx = int(p.get("clip_index", 0))
        if idx >= len(clip_urls):
            continue
        start = float(p.get("start_time", 0))
        end = float(p.get("end_time", start + 5.0))

        if clip_is_image[idx]:
            cache_key = (idx, round(end - start, 2))
            if cache_key not in _image_video_cache:
                converted_bytes = await _image_to_video_clip(clip_bytes_list[idx], end - start)
                _image_video_cache[cache_key] = (
                    await _upload_broll_clip(converted_bytes, f"broll-custom-{job_id}-{idx}-img")
                    if converted_bytes else None
                )
            url = _image_video_cache[cache_key]
            if not url:
                print(f"[ZapCap/customBroll] image→video conversion failed for clip {idx} — skipping placement", flush=True)
                continue
        else:
            url = clip_urls[idx]

        custom_brolls.append({
            "startTime": start,
            "endTime": end,
            "url": url,
        })

    if not custom_brolls:
        raise HTTPException(status_code=400, detail="No valid placements after mapping — check clip_index values")

    # Create a new ZapCap task on the same video with customBrolls
    headers = await _zapcap_headers()
    task_payload = {
        "templateId": job.get("template_id", "beast"),
        "language": job.get("language", "en"),
        "autoApprove": True,
        "transcribeSettings": {
            "broll": {
                "customBrolls": custom_brolls,
            }
        },
    }
    # Preserve export settings from parent job if present
    output_mode = job.get("output_mode", "composited")
    quality = job.get("quality", "standard")
    export_settings: dict = {}
    if output_mode == "transparent":
        export_settings["outputMode"] = "transparent"
        if job.get("video_width") and job.get("video_height"):
            export_settings["width"] = job["video_width"]
            export_settings["height"] = job["video_height"]
    elif output_mode == "greenScreen":
        export_settings["greenScreen"] = True
    if quality != "standard":
        export_settings["quality"] = quality
    if export_settings:
        task_payload["exportSettings"] = export_settings

    async with _httpx_cb.AsyncClient(timeout=60) as client:
        r = await client.post(
            f"{_ZAPCAP_BASE}/videos/{zapcap_video_id}/task",
            json=task_payload,
            headers=headers,
        )
        if r.status_code not in (200, 201):
            raise HTTPException(status_code=502, detail=f"ZapCap task failed: {r.text}")
        zapcap_task_id = r.json().get("taskId") or r.json().get("id")
        if not zapcap_task_id:
            raise HTTPException(status_code=502, detail=f"ZapCap returned no taskId: {r.text}")

    new_job_id = _uuid3.uuid4().hex
    now = datetime.now(timezone.utc).isoformat()
    await db["zapcap_jobs"].insert_one({
        "job_id": new_job_id,
        "user_id": user_id,
        "zapcap_video_id": zapcap_video_id,
        "zapcap_task_id": zapcap_task_id,
        "template_id": job.get("template_id", "beast"),
        "language": job.get("language", "en"),
        "output_mode": output_mode,
        "quality": quality,
        "video_url": job.get("video_url"),
        "parent_job_id": job_id,
        "clip_urls": clip_urls,
        "placements": placement_list,
        "status": "pending",
        "created_at": now,
    })

    print(
        f"[CustomBroll] job={new_job_id} parent={job_id} video={zapcap_video_id} "
        f"task={zapcap_task_id} clips={len(clip_urls)} brolls={len(custom_brolls)}",
        flush=True,
    )
    return UriResponse.get_single_data_response("zapcap_job", {"job_id": new_job_id})
