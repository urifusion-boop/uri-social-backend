"""
Jane + Ads — the real Meta Marketing API adapter (engineering work-split item 2.2,
"Meta Marketing API integration"). Implements AdPlatformAdapter against Meta's live
Graph API — creating an actual campaign -> ad set -> ad, reading real per-ad spend,
and pausing runaway ads. Drop-in replacement for MockAdPlatformAdapter; the decision
engine, wallet, caps, and fairness engine need no changes to use this instead.

Verified end-to-end against a real Ad Account (PAUSED, zero-spend — no payment method
was attached when the campaign/ad-set/ad chain was first proven out, so nothing could
actually deliver): campaign -> ad set -> ad creative -> ad all created successfully,
plus fetch_per_ad_spend/pause_ad against the live objects. Several real, Meta-specific
requirements only surfaced this way (not guessable from docs alone) and are now
encoded here:
  - Campaign creation requires `is_adset_budget_sharing_enabled` explicitly (we set it
    False — budget lives on the ad set, isolated per business via caps.py/fairness.py,
    not shared automatically across ad sets by Meta).
  - Ad set creation requires an explicit `bid_strategy` (LOWEST_COST_WITHOUT_CAP).
  - Meta enforces its own per-currency daily-budget floor (not pre-validated here —
    a too-small budget comes back as a descriptive API error, not a silent failure).
  - Ad creation requires REAL media — a text-only link creative is rejected ("Please
    specify the media to run with this ad"). CampaignPlan.creative (an AdCreative from
    creative.py) is required for this reason; there's no text-only fallback.

New campaigns/ad sets/ads are created PAUSED, not ACTIVE — a deliberate extra safety
margin for the first real integration; a human should review and activate in Ads
Manager rather than this code going live the instant it runs. Real-time, per-
conversation delivery is webhook-based on Meta's side (work-split item 2.4 — the
WhatsApp Cloud API migration, separate and not yet built); poll_conversations() here
falls back to Meta's own aggregate "messaging_conversation_started" insight metric,
returning only the DELTA since the last poll (tracked per campaign in Mongo) so
callers never double-charge a conversation that was already reported.

Video creatives (campaign roadmap Tier 3b) upload the hosted video to Meta via
`/advideos` (file_url — Meta fetches it directly, no re-streaming needed here),
poll until processing finishes, fetch a thumbnail, then build the ad creative's
`video_data` shape instead of `link_data`+picture. Verified live end-to-end
against the real Ad Account with a real (tiny, generated) test clip.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.config import settings
from .. import constants as C
from .. import messaging_ad
from .base import AdPlatformAdapter
from .. import constants as C
from ..destination import CTA_CHOICES, DestinationType, link_for_plan
from ..geo import meta_targeting_from_geo_named
from ..objectives import meta_objective, optimization_goal
from ..models import (
    CampaignObjective,
    CampaignPlan,
    ConversationDelivered,
    Goal,
    LaunchResult,
    PerAdSpend,
    Platform,
    SpendAuthorization,
)

COLLECTION = "jane_ads_meta_campaigns"

# Standard Meta insight action type for Click-to-WhatsApp conversation starts.
_CONVERSATION_ACTION_TYPE = "onsite_conversion.messaging_conversation_started_7d"

# Meta processes uploaded video asynchronously (verified live: a short vertical
# clip is typically ready in well under a minute) — poll rather than assume.
_VIDEO_POLL_ATTEMPTS = 20
_VIDEO_POLL_INTERVAL_SECONDS = 5

# Meta's `effective_status` values, translated to plain language for the campaign-
# list view — callers never see raw Ads-Manager jargon.
RETRY_DELAY_SECONDS = 4

_DELIVERY_LABELS = {
    "ACTIVE": "Active",
    "PAUSED": "Paused",
    "CAMPAIGN_PAUSED": "Paused",
    "ADSET_PAUSED": "Paused",
    "PENDING_REVIEW": "In review",
    "DISAPPROVED": "Needs changes",
    "PREAPPROVED": "Scheduled",
    "PENDING_BILLING_INFO": "Needs billing info",
    "ARCHIVED": "Archived",
    "DELETED": "Deleted",
    "IN_PROCESS": "Processing",
    "WITH_ISSUES": "Needs attention",
}


class MetaAPIError(Exception):
    """A Graph API call returned an error payload, or the adapter is misconfigured."""

    def __init__(self, message: str, code: Optional[int] = None, subcode: Optional[int] = None,
                 user_message: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.subcode = subcode
        # Meta's own words for the person (error_user_msg / error_user_title), without our
        # step name or Meta's codes. The full message above stays for logs.
        self.user_message = user_message

    # Meta's ad-account-level throttle ("There have been too many calls to this
    # ad-account") — code 80004 is the specific ads-management rate limit; codes
    # 4/17/32/613 are the general API-wide rate limits Meta also uses. Distinct
    # from a real failure: it's temporary and clears on its own, so callers
    # should tell the user to wait rather than treating it as a hard error.
    _RATE_LIMIT_CODES = {80004, 4, 17, 32, 613}

    @property
    def is_rate_limited(self) -> bool:
        return self.code in self._RATE_LIMIT_CODES


class WhatsAppNotLinked(MetaAPIError):
    """Meta refused a WhatsApp ad because the number isn't linked to the Page it runs
    on. Linking is a manual step in Meta that only the Page's owner can do, so the
    launch stops and says how — it never quietly becomes a lesser link ad."""

    def __init__(self, message: str, page_id: str, whatsapp_number: str,
                 code: Optional[int] = None, subcode: Optional[int] = None) -> None:
        super().__init__(message, code=code, subcode=subcode)
        self.page_id = page_id
        self.whatsapp_number = whatsapp_number


# How Meta says "this Page can't send people to WhatsApp": the number isn't linked
# (1487246), review fails on it (2446880), or the ad is refused outright with
# "Invalid ad campaign destination type" (2446509, live 2026-10-21 on a client Page
# with no WhatsApp linked).
_WHATSAPP_REFUSALS = {1487246, 2446880, 2446509}


def _whatsapp_refusal(data: dict) -> bool:
    return (data.get("error") or {}).get("error_subcode") in _WHATSAPP_REFUSALS


def _raise_for_error(data: dict, context: str) -> None:
    if "error" in data:
        err = data["error"]
        # Meta's `error_user_msg`/`error_user_title` are the human-readable, actionable
        # reason (e.g. "Budget is too low — Your ad set budget must be more than
        # NGN1,400.00"); the generic `message` is usually just "Invalid parameter".
        # Prefer the human copy so the reason reaches the user instead of a code.
        user_title = err.get("error_user_title")
        user_msg = err.get("error_user_msg")
        human = " — ".join(p for p in (user_title, user_msg) if p)
        detail = human or err.get("message") or "unknown error"
        raise MetaAPIError(
            f"{context}: {detail} (code={err.get('code')}, subcode={err.get('error_subcode')})",
            code=err.get("code"),
            subcode=err.get("error_subcode"),
            user_message=user_msg or user_title or "",
        )


# Refusals worth explaining in our own words: what happened, in the client's terms.
_PLAIN_BY_SUBCODE = {
    1815707: ("Meta wouldn't run this ad because it had no button for starting a chat, "
              "which an ad meant to start chats needs."),
}


def plain_message(e: MetaAPIError) -> str:
    """What the client is shown when Meta refuses a launch: no step names, no codes."""
    if e.subcode in _PLAIN_BY_SUBCODE:
        return _PLAIN_BY_SUBCODE[e.subcode]
    readable = (e.user_message or "").strip()
    if readable:
        return f"Meta didn't accept the ad: {readable.rstrip('.')}."
    return ("Meta didn't accept the ad and didn't say why. Please try again in a few minutes; "
            "if it keeps happening, contact support.")


def _wants_multi_destination(destination_type, is_followers_goal: bool) -> bool:
    """Whether this campaign gets the multi-inbox messaging format (Messenger,
    Instagram and WhatsApp on one ad). Never, now.

    Live-reported 2026-11-30: a client picked WhatsApp only and the ad set came out
    with all three inboxes ticked — and on the Page's default WhatsApp number, since
    that format carries no number of its own. The client chooses ONE destination, so
    the ad runs to that one: WhatsApp on the client's own number, or Instagram DMs.
    """
    return False


# Meta's "customer lifecycle strategy" on a Sales ad set: ad_set_goal type 0 (BROAD)
# is Ads Manager's "Get conversions from all audiences". Left unset, the ad set shows
# an empty choice there (live-reported 2026-11-30).
_ALL_AUDIENCES_GOAL = {"type": 0}
# Meta saying ad_set_goal is not available for this account/objective, or not as sent.
_AD_SET_GOAL_REFUSALS = {1870252, 1870253, 1870258}


def _ad_set_goal_refused(data: dict) -> bool:
    err = data.get("error") or {}
    return (err.get("error_subcode") in _AD_SET_GOAL_REFUSALS
            or "ad_set_goal" in str(err.get("message") or ""))


# Words Meta uses when it refuses a messaging DESTINATION rather than the ad set.
_ROUTING_WORDS = ("whatsapp", "instagram", "messenger", "destination", "messaging")


def _is_routing_refusal(error: dict) -> bool:
    text = " ".join(str(error.get(k) or "") for k in
                    ("message", "error_user_title", "error_user_msg")).lower()
    return any(w in text for w in _ROUTING_WORDS)


# The manual campaign targets every city with a 25-mile radius around it. A city key
# with no radius is Meta's administrative boundary, which for most Nigerian cities is
# far tighter than where the people who live and shop there actually are — part of why
# Jane's audiences priced 3-6x the manual one's per thousand impressions.
_CITY_RADIUS = {"radius": 25, "distance_unit": "mile"}


def _advantage_age(targeting: dict) -> dict:
    """The client's age range, expressed the way Advantage+ audience accepts it.

    With Advantage+ audience on, Meta rejects a hard maximum age below 65 ("You can add
    a lower maximum age as a suggestion instead", subcode 1870189) and caps a hard
    minimum at 25. The manual campaign on the account shows the shape it wants: hard
    age_min/age_max as the outer fence, and the intended range in age_range, which
    Meta treats as the suggestion it starts from. The client's choice is kept intact
    there — it still drives delivery, it just is not a wall.
    """
    # An age_range already present IS the client's choice — a live ad set read back
    # from Meta, or an age edit that set it explicitly (live_edit). Only the hard
    # fences are derived from it; re-deriving the range from the fences would replace
    # "23-55" with "23-65" every time an unrelated field was edited.
    if targeting.get("age_range"):
        lo, hi = (int(v) for v in targeting["age_range"])
    else:
        lo, hi = targeting.get("age_min"), targeting.get("age_max")
        if lo is None and hi is None:
            return targeting
        lo, hi = int(lo or 18), int(hi or 65)
    return {**targeting,
            "age_min": min(lo, 25),
            "age_max": 65,
            "age_range": [lo, hi]}


def _with_city_radius(targeting: dict) -> dict:
    geo = (targeting or {}).get("geo_locations") or {}
    cities = geo.get("cities")
    if not cities:
        return targeting
    return {**targeting, "geo_locations": {
        **geo,
        "cities": [{**_CITY_RADIUS, **c} if isinstance(c, dict) and "radius" not in c else c
                   for c in cities],
    }}


def _raise_not_linked(data: dict, plan) -> None:
    err = data.get("error") or {}
    raise WhatsAppNotLinked(
        f"WhatsApp {plan.whatsapp_number} isn't linked to Page {plan.page_id}: "
        f"{err.get('error_user_msg') or err.get('message')}",
        page_id=plan.page_id, whatsapp_number=plan.whatsapp_number,
        code=err.get("code"), subcode=err.get("error_subcode"))


def creative_text(creative) -> tuple[str, str]:
    """The headline and description every ad is launched with. A creative that arrives
    without them gets them from its own copy, never a blank: a blank headline reads as
    an unfinished ad in Ads Manager and underperforms on Meta's own ad-quality checks."""
    body = (getattr(creative, "primary_text", "") or "").strip()
    headline = (getattr(creative, "headline", "") or "").strip()
    if not headline and body:
        headline = body.split(".")[0].split("!")[0].split("?")[0].strip()
    headline = headline[:40].rstrip(" ,;:-")
    # The description is the line under the headline: the copy's own closing sentence if
    # it has more than one, else the headline's neighbour in the body.
    sentences = [x.strip() for x in body.replace("!", ".").replace("?", ".").split(".") if x.strip()]
    description = next((x for x in reversed(sentences) if x.lower() != headline.lower()), "")
    return headline, description[:90].rstrip(" ,;:-")


def ad_copy(ad_id: str, creative) -> dict:
    """The words one launched ad runs with. A post run as an ad has no copy of its own here (its
    caption is the post's), so its text stays blank and Onebox reads it from Meta instead."""
    headline, description = creative_text(creative)
    body = "" if getattr(creative, "existing_post", None) else (getattr(creative, "primary_text", "") or "").strip()
    return {"ad_id": ad_id, "headline": "" if not body else headline, "text": body,
            "description": "" if not body else description}


class MetaAdPlatformAdapter(AdPlatformAdapter):
    """One instance per request/job. Backed by Mongo so the campaign_id ->
    business_id/ad_id mapping (and the conversation-count watermark) survives
    restarts — unlike the mock's in-memory dict, this adapter's state must."""

    def __init__(
        self,
        db: AsyncIOMotorDatabase,
        ad_account_id: Optional[str] = None,
        access_token: Optional[str] = None,
    ) -> None:
        self._db = db
        self._ad_account_id = ad_account_id or settings.META_AD_ACCOUNT_ID
        self._access_token = access_token or settings.META_SYSTEM_TOKEN
        self._graph_base = f"https://graph.facebook.com/{settings.FACEBOOK_API_VERSION}"
        if not self._ad_account_id:
            raise MetaAPIError("META_AD_ACCOUNT_ID is not configured")
        if not self._access_token:
            raise MetaAPIError("META_SYSTEM_TOKEN is not configured")

    async def _upload_video_to_meta(self, video_url: str) -> tuple[str, str]:
        """Upload an already-hosted video (Cloudinary) to Meta via `file_url` (Meta
        fetches it directly — no need to re-stream the bytes ourselves), poll until
        processing finishes, and grab a thumbnail for the ad creative's required
        `image_url`. Returns (video_id, thumbnail_url). Raises MetaAPIError if
        processing fails, produces no thumbnail, or doesn't finish in time."""
        async with httpx.AsyncClient(timeout=60) as client:
            upload_resp = await client.post(
                f"{self._graph_base}/act_{self._ad_account_id}/advideos",
                params={"access_token": self._access_token},
                data={"file_url": video_url, "name": f"JaneAds-video-{uuid.uuid4().hex[:8]}"},
            )
            upload_data = upload_resp.json()
            _raise_for_error(upload_data, "video upload")
            video_id = upload_data["id"]

            for _ in range(_VIDEO_POLL_ATTEMPTS):
                await asyncio.sleep(_VIDEO_POLL_INTERVAL_SECONDS)
                status_resp = await client.get(
                    f"{self._graph_base}/{video_id}",
                    params={"access_token": self._access_token, "fields": "status"},
                )
                status_data = status_resp.json()
                _raise_for_error(status_data, "video status fetch")
                video_status = status_data.get("status", {}).get("video_status")
                if video_status == "ready":
                    break
                if video_status == "error":
                    raise MetaAPIError(f"Meta failed to process the uploaded video ({video_id})",
                                       user_message="Meta couldn't process the video. Try a different video file")
            else:
                raise MetaAPIError(f"Video {video_id} did not finish processing in time",
                                   user_message="Meta is still processing the video. Launch again in a few minutes")

            thumb_resp = await client.get(
                f"{self._graph_base}/{video_id}/thumbnails",
                params={"access_token": self._access_token},
            )
            thumb_data = thumb_resp.json()
            _raise_for_error(thumb_data, "video thumbnail fetch")
            thumbs = thumb_data.get("data", [])
            if not thumbs:
                raise MetaAPIError(f"No thumbnail available for video {video_id}")
            thumbnail_url = next((t["uri"] for t in thumbs if t.get("is_preferred")), thumbs[0]["uri"])

        return video_id, thumbnail_url

    async def launch_campaign(
        self, plan: CampaignPlan, auth: SpendAuthorization
    ) -> LaunchResult:
        meta_plans = [p for p in plan.platforms if p.platform == Platform.META]
        if not meta_plans:
            raise ValueError("MetaAdPlatformAdapter only handles Platform.META plans")
        if not plan.page_id:
            raise ValueError("CampaignPlan.page_id is required to launch a real Meta campaign")
        if not plan.creative or not plan.creative.image_url:
            # Confirmed live: Meta rejects link-ad creation with no real media
            # attached ("Please specify the media to run with this ad"), so this
            # can't fall back to a text-only placeholder.
            raise ValueError("CampaignPlan.creative.image_url is required to launch a real Meta campaign")
        # A followers/engagement campaign routes nowhere off-platform — every other
        # goal sends the tap to the brand's chosen destination, so without a usable
        # one there's nothing for the ad to open. Blocked here too (the router's
        # ads_connection gate checks first) so a missing destination can never
        # silently ship a dead-end ad.
        # The OBJECTIVE counts as much as the goal now that the client picks it.
        # A Followers campaign is Page engagement with no WhatsApp routing at all;
        # leaving destination_type=WHATSAPP on it while optimising for POST_ENGAGEMENT
        # is a pair Meta rejects outright — "Performance goal isn't available … with
        # your campaign objective" (code=100, subcode=2446286). Live-caught by
        # launching each objective against the real ad account.
        is_followers_goal = (
            plan.goal == Goal.FOLLOWERS or plan.objective == CampaignObjective.FOLLOWERS
        )
        destination = link_for_plan(plan)
        dest_link = destination.link
        headline, description = creative_text(plan.creative)
        # A WhatsApp ad uses Meta's own WhatsApp destination or it doesn't launch — never
        # quietly a link ad pointing at wa.me, which Meta flags ("To receive messages in
        # WhatsApp, you must set it as the destination", #2446860), can't count a
        # conversation and can't be edited in Ads Manager.
        if (not is_followers_goal and destination.type == DestinationType.WHATSAPP
                and not plan.whatsapp_number):
            raise ValueError("Add your WhatsApp number in Connected Accounts, so people who tap "
                             "your ad can message you on WhatsApp.")
        if not is_followers_goal and not dest_link:
            raise ValueError(
                f"CampaignPlan has no usable destination link for destination_type="
                f"'{destination.type.value}' — the ad would link nowhere"
            )
        # The real ad destination for every non-followers goal, resolved above by
        # destination.link_for_plan: the brand's own WhatsApp chat (wa.me/<number>,
        # pre-filled — a bare wa.me link opens an EMPTY chat with a stranger's number,
        # live-confirmed at 186 link clicks and zero messages), their website, or their
        # Instagram DMs (ig.me/m/<handle>). All three are plain link ads, so none of
        # them needs Meta's native per-brand messaging linking.
        platform_plan = meta_plans[0]

        total_budget_ngn = min(platform_plan.budget_ngn, auth.funded_amount_ngn)
        days = max(platform_plan.days, 1)
        # Meta wants budgets in the account currency's minor unit (kobo for NGN).
        # Meta also enforces its own daily-budget floor per currency; a too-small
        # budget will come back as a descriptive error from the API, not a silent
        # failure, so this is intentionally not pre-validated here.
        # The daily budget is split equally across the ad sets; ads sharing one share it.
        # abo: one ad set per ad. grouped: plan.ad_set_count ad sets, ads spread across them.
        from ..concepts import ad_set_for, ad_set_total
        n_ads = 1 + len(plan.concepts)
        n_adsets = ad_set_total(n_ads, plan.ad_layout, plan.ad_set_count)
        split_adsets = n_adsets > 1
        daily_budget_minor = max(int((total_budget_ngn / days / n_adsets) * 100), 100)
        # A real end date, not just a `days` number in copy — without this the ad
        # set has no natural stop and would run (and spend) indefinitely once
        # activated. Measured from creation, not activation: if a campaign sits
        # PAUSED for a while before someone activates it, its window is simply
        # shorter (or already elapsed, in which case it safely won't deliver) —
        # that's a minor UX gap, not a spend-safety one, since PAUSED never spends.
        start_time = datetime.now(timezone.utc)
        end_time = start_time + timedelta(days=days)

        # Video needs its own upload + processing step BEFORE anything is created
        # on Meta — if the video fails to process, nothing (campaign/ad set) gets
        # created only to be orphaned.
        video_id: Optional[str] = None
        video_thumbnail_url: Optional[str] = None
        # An existing post runs as itself, so there is nothing to upload — and for a video
        # post image_url is only its thumbnail, which is not a video.
        if plan.creative.is_video and not plan.creative.existing_post:
            video_id, video_thumbnail_url = await self._upload_video_to_meta(plan.creative.image_url)

        # Meta has no transaction across these four creates. Live-confirmed: a launch
        # that failed at the ad-set step (Meta rejecting an unlinked WhatsApp number)
        # left the already-created campaign behind on the ad account with NO row in
        # our DB — invisible in 'My Campaigns' and unmanageable from the app. Six such
        # orphans were found on the real account. Track what we created and undo it on
        # any failure, so a partial launch never leaves anything behind.
        # Meta's NATIVE Click-to-WhatsApp, or a plain wa.me link ad?
        #
        # Native is the better ad by some distance: Meta optimises for conversations
        # actually started rather than link clicks, and it is the only form that fires
        # messaging_conversation_started — a wa.me link ad can never report a single
        # conversation, which is why those campaigns showed "WhatsApp conversations 0"
        # and "cost per conversation N/A" while genuinely running and delivering clicks.
        #
        # It has one hard requirement: the number must be LINKED to the Page inside
        # Meta. Without that, create fails with "This WhatsApp phone number is not
        # linked to your account" (code=100, subcode=1487246) and review fails with
        # #2446880 — both live-confirmed, and the reason this was originally abandoned.
        # Whether the number is linked is decided by DRY-RUNNING the real ad set
        # payload, not by reading a Page field. GET /{page}?fields=whatsapp_number,
        # has_whatsapp_number is not a usable oracle: for a Page that Meta will
        # happily accept a native CTWA ad set on, both fields come back ABSENT, so
        # the old check returned False and silently downgraded every such campaign
        # to a wa.me link ad (and 409'd the launch gate). Live-verified 2026-09-09
        # on Page 203213912878798, whose fields are empty while
        # destination_type=WHATSAPP + promoted_object={page_id} validates clean.
        #
        # execution_options=['validate_only'] runs Meta's full validation and
        # creates nothing, so asking is free and the answer is the same one the
        # real create would give: valid means native works, subcode 1487246 means
        # that number is not linked to this Page. It runs after the campaign
        # exists because validation needs a real campaign_id.
        # A WhatsApp ad uses Meta's own WhatsApp destination or it doesn't launch. It is
        # never quietly built as a link ad pointing at wa.me: Meta flags those ("To
        # receive messages in WhatsApp, you must set it as the destination", #2446860),
        # they can't count a conversation, and Ads Manager rejects their edits.
        want_native_whatsapp = bool(
            not is_followers_goal
            and destination.type == DestinationType.WHATSAPP
            and plan.whatsapp_number
        )
        use_native_whatsapp = want_native_whatsapp
        # Any campaign whose tap opens a chat gets the manual campaign's
        # multi-destination format first (see the ad set create below).
        use_multi_destination = _wants_multi_destination(destination.type, is_followers_goal)

        campaign_id = ""
        adset_id = ""
        creative_id = ""
        # Existing posts Meta would not run with this campaign's button, run instead as new
        # ads made from the same picture/video and caption (recorded on the campaign).
        posts_run_as_new_ads: list[dict] = []
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                campaign_resp = await client.post(
                    f"{self._graph_base}/act_{self._ad_account_id}/campaigns",
                    params={"access_token": self._access_token},
                    json={
                        "name": f"JaneAds-{plan.business_id}-{plan.goal.value}",
                        # A followers campaign is real Page engagement; every other goal
                        # sends the tap to a wa.me link, which is traffic off-platform —
                        # OUTCOME_TRAFFIC is the objective that allows LINK_CLICKS
                        # optimisation (confirmed live against the real ad account).
                        # OUTCOME_TRAFFIC is what allows LINK_CLICKS optimisation for a
                        # link ad. A followers campaign and a native Click-to-WhatsApp
                        # one are both real on-platform engagement, so both take
                        # OUTCOME_ENGAGEMENT — CONVERSATIONS optimisation is not
                        # available under OUTCOME_TRAFFIC.
                        # THE CLIENT'S choice, not one Jane derived from the goal.
                        # Every campaign used to come out OUTCOME_ENGAGEMENT or
                        # OUTCOME_TRAFFIC whatever the client actually wanted, so Ads
                        # Manager showed them "Objective: Engagement" for a campaign
                        # they had asked to be about sales. objectives.py holds the
                        # mapping, validated against the live ad account.
                        "objective": meta_objective(plan.objective),
                        "status": "PAUSED",
                        "special_ad_categories": [],
                        # Budget lives on the ad set (per-business isolation via caps.py/
                        # fairness.py), not shared automatically across ad sets by Meta.
                        "is_adset_budget_sharing_enabled": False,
                    },
                )
                campaign_data = campaign_resp.json()
                _raise_for_error(campaign_data, "campaign creation")
                campaign_id = campaign_data["id"]

                adset_payload = {
                    "name": f"JaneAds-{plan.business_id}-adset",
                    "campaign_id": campaign_id,
                    "daily_budget": daily_budget_minor,
                    "billing_event": "IMPRESSIONS",
                    "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
                    # Targeting matched setting-for-setting to the one campaign on this
                    # account that was set up by hand in Ads Manager — which delivered
                    # cheaper conversations from better people than any Jane campaign.
                    # The geography, age and interests are still the client's; what is
                    # copied is how Ads Manager asks Meta to deliver against them.
                    #
                    # advantage_audience 1, with geo as an individual Advantage+
                    # setting, exactly as the manual ad set has it. This used to be 0
                    # deliberately, so the plan card's named interests and areas would
                    # be the literal audience. Ads Manager's default of 1 lets Meta reach
                    # beyond them where it predicts results, and that is the setup that
                    # performed; the card now says so (plan_fields).
                    #
                    # Placements and language are left to Meta, as on the manual ad set.
                    # They were briefly forced to Facebook+Instagram and English, which
                    # moved Jane AWAY from the campaign that worked — it has neither.
                    "targeting": _advantage_age(_with_city_radius({
                        **(await meta_targeting_from_geo_named(
                            plan.geo,
                            region=(plan.geo.city if plan.geo else ""),
                            access_token=self._access_token,
                        )),
                        **plan.audience_targeting,
                        "brand_safety_content_filter_levels": ["FACEBOOK_RELAXED", "AN_RELAXED"],
                        "user_age_unknown": False,
                        "targeting_automation": {"advantage_audience": 1,
                                                 "individual_setting": {"geo": 1}},
                    })),
                    "regional_regulated_categories": ["VOLUNTARY_VERIFICATION"],
                    "status": "PAUSED",
                    **({"ad_set_goal": _ALL_AUDIENCES_GOAL}
                       if meta_objective(plan.objective) == "OUTCOME_SALES" else {}),
                    "start_time": start_time.isoformat(),
                    "end_time": end_time.isoformat(),
                }
                # The optimisation the CLIENT's objective implies, given where the tap
                # goes. A Click-to-WhatsApp ad under ENGAGEMENT optimises for
                # CONVERSATIONS; the same objective on a link ad has no conversation to
                # count and optimises for POST_ENGAGEMENT instead. The branches below
                # still own the WhatsApp ROUTING (destination_type, promoted_object) —
                # only the goal itself comes from the objective now.
                adset_payload["optimization_goal"] = optimization_goal(
                    plan.objective, is_whatsapp=use_native_whatsapp)

                if is_followers_goal:
                    # Grow the Page's own following — confirmed live shape (Meta Marketing
                    # API docs): same OUTCOME_ENGAGEMENT campaign objective as a Click-to-
                    # WhatsApp ad, but POST_ENGAGEMENT optimization and no WhatsApp routing
                    # at all (no destination_type, no promoted_object.whatsapp_phone_number).
                    #
                    # NO promoted_object either, despite the ad-level error asking for
                    # one: adding it makes Meta reject the AD SET with "Performance goal
                    # isn't available" (subcode 2446286), whichever optimisation is
                    # used. Probed directly — PAGE_LIKES and POST_ENGAGEMENT both
                    # validate without it and both fail with it.
                    pass
                else:
                    # Optimize for started WhatsApp conversations, routed to the brand's
                    # own number. `promoted_object.whatsapp_phone_number` is confirmed live:
                    # Meta validates it's actually linked to this page/account and rejects
                    # with a specific, clear error if not — a free pre-flight check.
                    # wa.me LINK ad, not Meta's native Click-to-WhatsApp. The native
                    # form (destination_type=WHATSAPP + promoted_object.
                    # whatsapp_phone_number) requires that exact number to be linked to
                    # the Page inside Meta — a manual, per-number step with no partner
                    # API — and it rejected every launch with "This WhatsApp phone
                    # number is not linked to your account" (code=100, subcode=1487246),
                    # live-confirmed on a real brand number. Since every brand now runs
                    # from URI's ONE shared Page, that would mean hand-linking each
                    # client's number to it, which does not scale.
                    #
                    # A plain https://wa.me/<number> link needs no linking at all and is
                    # what whatsapp.py's own design already assumed ("no per-brand
                    # Facebook Page required, just their number"). Optimising for
                    # LINK_CLICKS is the matching goal — CONVERSATIONS only counts
                    # native WhatsApp threads Meta can see, which is precisely why the
                    # native form above is used whenever the Page actually allows it.
                    if use_native_whatsapp:
                        adset_payload["destination_type"] = "WHATSAPP"
                        # Meta validates this pair at create time and rejects a number
                        # that isn't linked to the Page — the check before the campaign
                        # was created exists so that rejection can't reach a client.
                        adset_payload["promoted_object"] = {
                            "page_id": plan.page_id,
                            "whatsapp_phone_number": plan.whatsapp_number,
                        }
                    elif plan.objective != CampaignObjective.AWARENESS:
                        # Awareness stays on REACH: Meta refuses LINK_CLICKS under
                        # OUTCOME_AWARENESS (subcode 2490408).
                        adset_payload["optimization_goal"] = "LINK_CLICKS"

                # The manual campaign's routing: ONE ad set whose destination covers
                # Messenger, Instagram DMs and WhatsApp, with Meta opening whichever
                # inbox each person actually uses. Tried first on any messaging
                # campaign; if Meta refuses it for this Page (an inbox not connected,
                # say) the WhatsApp-only path below runs exactly as before, so a Page
                # that worked yesterday cannot stop working today.
                adset_data = None
                if use_multi_destination:
                    multi_payload = {
                        **{k: v for k, v in adset_payload.items()
                           if k not in ("destination_type", "promoted_object")},
                        **messaging_ad.adset_messaging_fields(plan.page_id),
                        "optimization_goal": "CONVERSATIONS",
                    }
                    multi_resp = await client.post(
                        f"{self._graph_base}/act_{self._ad_account_id}/adsets",
                        params={"access_token": self._access_token},
                        json=multi_payload,
                    )
                    multi_data = multi_resp.json()
                    multi_err = multi_data.get("error") or {}
                    # Only a refusal about the ROUTING falls back — an inbox this Page
                    # hasn't connected. Anything else (a bad bid, a budget floor) would
                    # fail the WhatsApp-only create identically, so it surfaces as
                    # itself, here, rather than costing a second create and arriving
                    # under a misleading "multi-destination refused" log line. Same
                    # rule the 1487246 fallback below already follows.
                    if multi_err and _is_routing_refusal(multi_err):
                        print(f"[MetaAds] multi-destination messaging refused for page "
                              f"{plan.page_id} ({multi_err.get('message')}) — "
                              f"using the WhatsApp-only ad set", flush=True)
                        use_multi_destination = False
                    else:
                        adset_payload, adset_data = multi_payload, multi_data
                if adset_data is None:
                    adset_resp = await client.post(
                        f"{self._graph_base}/act_{self._ad_account_id}/adsets",
                        params={"access_token": self._access_token},
                        json=adset_payload,
                    )
                    adset_data = adset_resp.json()
                # An ad account Meta hasn't opened the lifecycle setting to refuses the
                # field itself. The ad set is still the one the client asked for, so it
                # is created without it rather than failing the launch.
                if "ad_set_goal" in adset_payload and _ad_set_goal_refused(adset_data):
                    print(f"[MetaAds] customer lifecycle strategy refused "
                          f"({(adset_data.get('error') or {}).get('message')}) — "
                          f"creating the ad set without it", flush=True)
                    adset_payload = {k: v for k, v in adset_payload.items() if k != "ad_set_goal"}
                    adset_resp = await client.post(
                        f"{self._graph_base}/act_{self._ad_account_id}/adsets",
                        params={"access_token": self._access_token},
                        json=adset_payload,
                    )
                    adset_data = adset_resp.json()

                # Meta is the only reliable oracle for "is this number linked to this
                # Page", and it answers by refusing the create. The ad stays a WhatsApp
                # ad: the client is told to link the number and launch again, rather
                # than being given a link ad that can never count a conversation.
                if want_native_whatsapp and _whatsapp_refusal(adset_data):
                    _raise_not_linked(adset_data, plan)

                # Named areas carry their REAL boundaries, which are far smaller than
                # the radius pins they replaced — a named neighbourhood estimates
                # thousands where a 2km pin estimated hundreds of thousands. Three of
                # those plus a detailed interest list can leave an audience Meta simply
                # refuses to serve: "The configured audience is not valid — Broaden your
                # audience" (code=100, subcode=2446395). Live-reported on a plan for
                # Opebi + Allen Avenue + Ogba that estimated a reach of 1,000.
                #
                # Widen one rung at a time and re-ask, rather than failing the launch or
                # jumping straight to nationwide. The campaign then lands at the tightest
                # geography Meta will actually deliver to, which is the honest answer to
                # "where should this run" — and each attempt builds a NEW payload, since
                # httpx holds a reference to what was already sent.
                widened_to = ""
                while (adset_data.get("error") or {}).get("error_subcode") == 2446395:
                    from ..geo import widen_targeting

                    broader = await widen_targeting(
                        adset_payload["targeting"],
                        (plan.geo.city if plan.geo else ""),
                        self._access_token,
                    )
                    if broader is None:
                        break
                    widened_to = json.dumps(broader.get("geo_locations"))
                    print(f"[MetaAds] audience too narrow to deliver — widening to {widened_to}",
                          flush=True)
                    adset_payload = {**adset_payload, "targeting": broader}
                    adset_resp = await client.post(
                        f"{self._graph_base}/act_{self._ad_account_id}/adsets",
                        params={"access_token": self._access_token},
                        json=adset_payload,
                    )
                    adset_data = adset_resp.json()

                _raise_for_error(adset_data, "ad set creation")
                adset_id = adset_data["id"]

                async def _creative_and_ad(ad_creative, for_adset: str, vid, thumb, suffix: str = ""):
                    """One creative and its ad inside an ad set."""
                    headline, description = creative_text(ad_creative)
                    if is_followers_goal:
                        message = ad_creative.primary_text or ad_creative.headline or "Follow us for more!"
                        # LIKE_PAGE drives the tap straight to following the Page — confirmed
                        # live shape (Meta Marketing API docs), no link/WhatsApp routing at all.
                        cta = {"type": "LIKE_PAGE", "value": {"page": plan.page_id}}
                    else:
                        message = ad_creative.primary_text or ad_creative.headline or "Chat with us on WhatsApp!"
                        # The tap opens the brand's chosen destination through a plain link
                        # (see the ad set above for why this is a link ad and not Meta's
                        # native Click-to-WhatsApp). For photo ads the destination is
                        # link_data.link itself; video_data has no link field of its own
                        # (confirmed against Meta's AdCreativeVideoData reference), so there
                        # the destination has to ride on the CTA's value.link — which
                        # WHATSAPP_MESSAGE refuses to carry. destination.meta_cta owns that
                        # whole choice.
                        if use_native_whatsapp:
                            # The native button carries no link: the ad set's
                            # destination_type/promoted_object own the routing, and
                            # WHATSAPP_MESSAGE refuses a value.link (which is exactly why
                            # the link-ad path can't use it). Works for photo and video
                            # alike, since neither needs a link on the CTA here.
                            cta = {"type": "WHATSAPP_MESSAGE"}
                        else:
                            cta = destination.meta_call_to_action(ad_creative.is_video)
                    # The button an existing post carries is the one this campaign's own ad
                    # would have: the ad set is optimised for that action (replies for a
                    # chat ad), and Meta refuses an ad whose button doesn't lead there.
                    post_button = cta
                    if ad_creative.is_video:
                        object_story_spec = {
                            "page_id": plan.page_id,
                            "video_data": {
                                "video_id": vid,
                                "image_url": thumb,
                                "message": message,
                                # Left out, Ads Manager shows "no headline / no description"
                                # on the ad.
                                **({"title": headline} if headline else {}),
                                **({"link_description": description} if description else {}),
                                "call_to_action": cta,
                            },
                        }
                    else:
                        object_story_spec = {
                            "page_id": plan.page_id,
                            "link_data": {
                                "message": message,
                                **({"name": headline} if headline else {}),
                                **({"description": description} if description else {}),
                                # LIKE_PAGE ignores this link (the button does the follow action
                                # itself), so the Page's own URL is the sensible placeholder
                                # there. For every other goal this is the REAL destination:
                                # wa.me/<the brand's number>. It used to be a bare
                                # "https://wa.me/" with no number, which went nowhere.
                                # A native Click-to-WhatsApp ad routes through the ad set,
                                # not through a link — Meta rejects a wa.me URL sitting in a
                                # link-destination field (#2446860), which is what Ads
                                # Manager complains about on the link-ad form.
                                "link": (
                                    f"https://www.facebook.com/{plan.page_id}"
                                    if (is_followers_goal or use_native_whatsapp)
                                    else dest_link
                                ),
                                "picture": ad_creative.image_url,
                                "call_to_action": cta,
                            },
                        }
                    creative_body = {
                        "name": f"JaneAds-{plan.business_id}-creative{suffix}",
                        "object_story_spec": object_story_spec,
                    }
                    if use_multi_destination:
                        # The manual ad's creative: the Messenger button on the story, one
                        # call-to-action per inbox in the asset feed, the welcome message
                        # with its ice-breaker, a headline, and Meta's standard creative
                        # enhancements opted in. An API-created creative defaults every
                        # enhancement to OPT_OUT, which is most of what made Jane's ad a
                        # lesser version of the same ad.
                        cta_type = CTA_CHOICES.get(destination.cta, ("", "CONTACT_US"))[1]
                        post_button = messaging_ad.primary_call_to_action(cta_type)
                        ig = await self._instagram_ids(plan.page_id)
                        story = {"page_id": plan.page_id}
                        if ig.get("id"):
                            story["instagram_user_id"] = ig["id"]
                        common = {
                            "message": message,
                            "call_to_action": messaging_ad.primary_call_to_action(cta_type),
                            "page_welcome_message": messaging_ad.welcome_message(),
                        }
                        if ad_creative.is_video:
                            story["video_data"] = {
                                "video_id": vid, "image_url": thumb,
                                "title": ad_creative.headline or "", **common,
                            }
                        else:
                            story["link_data"] = {
                                "link": "https://fb.com/messenger_doc/",
                                "name": ad_creative.headline or "",
                                "picture": ad_creative.image_url, **common,
                            }
                        creative_body = {
                            "name": f"JaneAds-{plan.business_id}-creative{suffix}",
                            "object_story_spec": story,
                            "asset_feed_spec": messaging_ad.asset_feed_spec(
                                cta_type, ig.get("ig_id", "")),
                            **messaging_ad.creative_extras(),
                        }
                    if ad_creative.existing_post:
                        try:
                            post_body = await self._existing_post_creative_body(
                                plan, ad_creative.existing_post, suffix, call_to_action=post_button)
                            return await _submit(post_body, for_adset, suffix)
                        except (MetaAPIError, ValueError) as refused:
                            if isinstance(refused, MetaAPIError) and (
                                    refused.is_rate_limited or isinstance(refused, WhatsAppNotLinked)):
                                raise
                            # The client asked for THIS goal (a chat, a visit, a follow); the
                            # post is only the content. So the goal stays, and the content is
                            # carried into a new ad exactly as published — only the post's
                            # existing likes and comments are lost.
                            print(f"[MetaAds] Meta won't run existing post "
                                  f"{ad_creative.existing_post.get('platform')}:"
                                  f"{ad_creative.existing_post.get('post_id')} with this campaign's "
                                  f"button ({refused}) — running its picture/video and caption as a "
                                  f"new ad with the same goal", flush=True)
                            fresh, fresh_vid, fresh_thumb = await self._new_ad_from_post(plan, ad_creative)
                            posts_run_as_new_ads.append(ad_creative.existing_post)
                            return await _creative_and_ad(fresh, for_adset, fresh_vid, fresh_thumb, suffix)
                    return await _submit(creative_body, for_adset, suffix)

                async def _submit(creative_body: dict, for_adset: str, suffix: str):
                    """Create the creative, then the ad that runs it."""
                    # Meta's code 2 means "temporarily unavailable, try again": asks are
                    # retried here rather than failing a launch of several ads at the last one.
                    for attempt in range(3):
                        creative_resp = await client.post(
                            f"{self._graph_base}/act_{self._ad_account_id}/adcreatives",
                            params={"access_token": self._access_token},
                            json=creative_body,
                        )
                        creative_data = creative_resp.json()
                        if (creative_data.get("error") or {}).get("code") != 2 or attempt == 2:
                            break
                        print(f"[MetaAds] creative creation temporarily unavailable, retrying "
                              f"({creative_body.get('name')})", flush=True)
                        await asyncio.sleep(RETRY_DELAY_SECONDS)
                    if want_native_whatsapp and _whatsapp_refusal(creative_data):
                        _raise_not_linked(creative_data, plan)
                    _raise_for_error(creative_data, "ad creative creation")
                    new_creative = creative_data["id"]

                    ad_resp = await client.post(
                        f"{self._graph_base}/act_{self._ad_account_id}/ads",
                        params={"access_token": self._access_token},
                        json={
                            "name": f"JaneAds-{plan.business_id}-ad{suffix}",
                            "adset_id": for_adset,
                            "creative": {"creative_id": new_creative},
                            "status": "PAUSED",
                        },
                    )
                    ad_data = ad_resp.json()
                    if ad_data.get("error"):
                        await self._delete_quietly(client, new_creative)
                    if want_native_whatsapp and _whatsapp_refusal(ad_data):
                        _raise_not_linked(ad_data, plan)
                    _raise_for_error(ad_data, "ad creation")
                    return new_creative, ad_data["id"]

                creative_id, ad_id = await _creative_and_ad(
                    plan.creative, adset_id, video_id, video_thumbnail_url)
                ad_ids = [ad_id]
                ad_copies = [ad_copy(ad_id, plan.creative)]
                adset_ids = [adset_id]
                # Every other ad being tested: in an ad set already made, or a new one with
                # the same targeting and an equal share of the budget.
                for i, extra in enumerate(plan.concepts, start=2):
                    suffix = f"-{extra.concept or i}"
                    slot = ad_set_for(i - 1, n_ads, plan.ad_layout, plan.ad_set_count) if split_adsets else 0
                    if slot >= len(adset_ids):
                        extra_resp = await client.post(
                            f"{self._graph_base}/act_{self._ad_account_id}/adsets",
                            params={"access_token": self._access_token},
                            json={**adset_payload, "name": f"JaneAds-{plan.business_id}-adset{suffix}"},
                        )
                        extra_data = extra_resp.json()
                        _raise_for_error(extra_data, "ad set creation")
                        adset_ids.append(extra_data["id"])
                    target_adset = adset_ids[slot]
                    extra_vid, extra_thumb = (None, None)
                    if extra.is_video and not extra.existing_post:
                        extra_vid, extra_thumb = await self._upload_video_to_meta(extra.image_url)
                    _, extra_ad = await _creative_and_ad(extra, target_adset, extra_vid, extra_thumb, suffix)
                    ad_ids.append(extra_ad)
                    ad_copies.append(ad_copy(extra_ad, extra))
        except Exception:
            await self._rollback_partial_launch(campaign_id, creative_id)
            raise

        await self._db[COLLECTION].update_one(
            {"campaign_id": campaign_id},
            {"$set": {
                "campaign_id": campaign_id,
                "adset_id": adset_id,
                "ad_id": ad_id,
                "adset_ids": adset_ids,
                "ad_ids": ad_ids,
                "concepts": [c.concept for c in [plan.creative, *plan.concepts]],
                # What each ad says, so Onebox can tell Jane what a customer who tapped it saw.
                "ad_copies": ad_copies,
                "business_id": plan.business_id,
                "platform": "meta",
                # Set only for a multi-platform campaign — see CampaignPlan.campaign_group_id.
                "campaign_group_id": plan.campaign_group_id,
                "last_conversation_count": 0,
                # The billing basis this campaign was SOLD under, frozen here so the
                # meter can never re-base a live campaign onto a later fee change
                # (billing.py reads this per record). Campaigns launched before this
                # field existed fall back to C.LEGACY_AD_SPEND_MARKUP.
                "ad_spend_markup": C.AD_SPEND_MARKUP,
                # Whether this campaign can EVER report a conversation. Meta fires
                # onsite_conversion.messaging_conversation_started only for native
                # Click-to-WhatsApp; a wa.me link ad reports 0 forever — which is not
                # "nobody messaged", it is "unmeasurable". Without this flag the
                # dashboard's headline metric ("X people messaged you") renders a
                # confident zero on every fallback campaign, so it is recorded at the
                # moment the distinction is actually known.
                # Multi-destination messaging reports started conversations the
                # same way native Click-to-WhatsApp does.
                "conversations_measurable": bool(use_native_whatsapp or use_multi_destination),
                "existing_posts_run_as_new_ads": posts_run_as_new_ads,
                "created_at": datetime.now(timezone.utc),
            }},
            upsert=True,
        )

        notes = []
        if posts_run_as_new_ads:
            which = "post" if len(posts_run_as_new_ads) == 1 else f"{len(posts_run_as_new_ads)} posts"
            notes.append(
                f"Meta wouldn't run your {which} as published, so we ran the same picture and caption "
                f"as a new ad with the same goal. It starts without the post's existing likes and comments.")
        return LaunchResult(
            campaign_id=campaign_id,
            ad_ids={plan.business_id: ad_id},
            platforms=[Platform.META],
            launched=True,
            notes=notes,
        )

    async def _existing_post_creative_body(self, plan, post: dict, suffix: str,
                                           call_to_action: Optional[dict] = None) -> dict:
        """Creative that runs a post already published on the Page or its Instagram
        account, so the ad keeps the post's likes and comments. Instagram posts also
        need the linked Instagram account; Facebook posts are referenced as pageId_postId.

        `call_to_action` is the campaign's own button — Messenger for a chat ad, the link
        for a website ad. Without it a post runs with no way to start the chat the ad set
        is optimised for, and Meta refuses the ad ("Replies optimisation can only be used
        when ads are driving traffic to Messenger", subcode 1815707). Meta takes the
        button beside both post references (Marketing API: click-to-Messenger with
        object_story_id; Instagram posts as ads with source_instagram_media_id)."""
        button = {"call_to_action": call_to_action} if call_to_action else {}
        name = f"JaneAds-{plan.business_id}-creative{suffix}"
        post_id = str(post.get("post_id") or "")
        if post.get("platform") == "instagram":
            ig = await self._instagram_ids(plan.page_id)
            if not ig.get("id"):
                # The Page's own token may be unusable (an expired ads grant), but the
                # Instagram account the owner connected here names its Page too.
                linked = await self._db["social_connections"].find_one(
                    {"platform": "instagram", "page_id": plan.page_id, "connection_status": "active"},
                    sort=[("connected_at", -1)]) or {}
                if linked.get("ig_user_id"):
                    ig = {"id": str(linked["ig_user_id"])}
            if not ig.get("id"):
                raise ValueError("This Page has no linked Instagram account, so its Instagram "
                                 "posts can't run as an ad. Link it in the Page's settings.")
            # Meta allows one promoted object only: the post, never a story spec beside it.
            return {"name": name, "source_instagram_media_id": post_id,
                    "instagram_user_id": ig["id"], **button}
        story_id = post_id if "_" in post_id else f"{plan.page_id}_{post_id}"
        return {"name": name, "object_story_id": story_id, **button}

    async def _page_token(self, page_id: str) -> str:
        """The Page's own token, from the brand's ads connection ("" if there is none)."""
        conn = await self._db["social_connections"].find_one(
            {"page_id": page_id, "platform": "facebook_ads"}) or {}
        return conn.get("page_access_token") or ""

    async def _post_video_url(self, plan, post: dict) -> str:
        """A downloadable URL for a video post's video (its thumbnail is all the plan keeps)."""
        token = await self._page_token(plan.page_id)
        if not token:
            return ""
        post_id = str(post.get("post_id") or "")
        async with httpx.AsyncClient(timeout=20) as client:
            if post.get("platform") == "instagram":
                data = (await client.get(f"{self._graph_base}/{post_id}",
                                         params={"fields": "media_url", "access_token": token})).json()
                return data.get("media_url") or ""
            story_id = post_id if "_" in post_id else f"{plan.page_id}_{post_id}"
            data = (await client.get(f"{self._graph_base}/{story_id}",
                                     params={"fields": "attachments{media_type,target{id}}",
                                             "access_token": token})).json()
            attachment = ((data.get("attachments") or {}).get("data") or [{}])[0]
            video = (attachment.get("target") or {}).get("id")
            if not video:
                return ""
            data = (await client.get(f"{self._graph_base}/{video}",
                                     params={"fields": "source", "access_token": token})).json()
            return data.get("source") or ""

    async def _post_picture_url(self, plan, post: dict) -> str:
        """The post's picture as Meta serves it right now ("" if it can't be read)."""
        token = await self._page_token(plan.page_id)
        if not token:
            return ""
        post_id = str(post.get("post_id") or "")
        async with httpx.AsyncClient(timeout=20) as client:
            if post.get("platform") == "instagram":
                data = (await client.get(f"{self._graph_base}/{post_id}",
                                         params={"fields": "media_type,media_url,thumbnail_url,"
                                                           "children{media_type,media_url}",
                                                 "access_token": token})).json()
                if data.get("media_type") == "CAROUSEL_ALBUM":
                    first = next((c for c in (data.get("children") or {}).get("data") or []
                                  if c.get("media_type") == "IMAGE"), {})
                    return first.get("media_url") or ""
                return data.get("media_url") or data.get("thumbnail_url") or ""
            story_id = post_id if "_" in post_id else f"{plan.page_id}_{post_id}"
            data = (await client.get(f"{self._graph_base}/{story_id}",
                                     params={"fields": "full_picture", "access_token": token})).json()
            return data.get("full_picture") or ""

    async def _post_picture_copy(self, plan, ad_creative) -> str:
        """The post's picture copied onto our own storage, for a new ad to run on.

        Fetched fresh from Meta first (the link saved with the plan may have expired by
        launch time), then the saved link. Raises rather than launch an ad with no
        picture."""
        from app.utils.s3_upload import upload_bytes

        candidates = []
        try:
            candidates.append(await self._post_picture_url(plan, ad_creative.existing_post or {}))
        except Exception as e:
            print(f"[MetaAds] couldn't read the post's current picture: {e}", flush=True)
        candidates.append(ad_creative.image_url or "")
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            for url in filter(None, candidates):
                try:
                    resp = await client.get(url)
                except Exception as e:
                    print(f"[MetaAds] post picture download failed: {e}", flush=True)
                    continue
                kind = resp.headers.get("content-type", "")
                if resp.status_code == 200 and resp.content and kind.startswith("image/"):
                    return await upload_bytes(resp.content, folder="jane-ads/existing-posts")
                print(f"[MetaAds] post picture not usable (HTTP {resp.status_code}, {kind!r})",
                      flush=True)
        raise ValueError("Meta wouldn't run this post as it is, and its picture couldn't be "
                         "fetched to run it as a new ad. Choose another post, or upload the "
                         "picture instead.")

    async def _new_ad_from_post(self, plan, ad_creative):
        """The same post as a new ad: its own picture or video and its caption, nothing
        rewritten, so it can carry the campaign's button and goal. Returns the creative and,
        for a video, its uploaded video id and thumbnail."""
        fresh = ad_creative.model_copy(update={"existing_post": None})
        if not ad_creative.is_video:
            # The post's picture is a signed Instagram/Facebook CDN link that expires.
            # Handed to Meta as the ad's picture, it came out as an ad with the caption
            # and no image at all (live-reported 2026-11-30). A copy on our own storage
            # is what every other ad runs on.
            picture = await self._post_picture_copy(plan, ad_creative)
            return fresh.model_copy(update={"image_url": picture}), None, None
        video_url = await self._post_video_url(plan, ad_creative.existing_post or {})
        if not video_url:
            raise ValueError(
                "Meta wouldn't run this video post as it is, and its video couldn't be fetched "
                "to run it as a new ad. Choose another post, or upload the video instead.")
        vid, thumb = await self._upload_video_to_meta(video_url)
        return fresh, vid, thumb

    async def _delete_quietly(self, client: httpx.AsyncClient, object_id: str) -> None:
        """Best effort: remove a creative whose ad Meta refused."""
        try:
            await client.delete(f"{self._graph_base}/{object_id}",
                                params={"access_token": self._access_token})
        except Exception:
            pass

    async def _instagram_ids(self, page_id: str) -> dict:
        """The Page's Instagram business id and LEGACY id, or {} if unknowable.

        The Instagram leg of a multi-destination ad deep-links by the legacy id, which
        the shared ads token cannot read — Graph returns "missing permissions" for every
        Instagram account it is asked about. The Page's own token can, and it is on the
        brand's ads connection. Best-effort: without it the ad still runs on Messenger
        and WhatsApp.
        """
        try:
            conn = await self._db["social_connections"].find_one(
                {"page_id": page_id, "platform": "facebook_ads"}) or {}
            token = conn.get("page_access_token") or ""
            if not token:
                return {}
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.get(
                    f"{self._graph_base}/{page_id}",
                    params={"fields": "instagram_business_account{id,ig_id}",
                            "access_token": token},
                )
            account = (resp.json() or {}).get("instagram_business_account") or {}
            return {"id": str(account.get("id") or ""),
                    "ig_id": messaging_ad.instagram_legacy_id(resp.json())}
        except Exception as e:
            print(f"[MetaAds] instagram id lookup failed for page {page_id}: {e}", flush=True)
            return {}

    async def _rollback_partial_launch(self, campaign_id: str, creative_id: str = "") -> None:
        """Undo a launch that failed midway, so Meta is never left holding a campaign
        our DB doesn't know about (see launch_campaign). Deleting the campaign cascades
        to its ad set and ad — same as delete_campaign — so only the campaign and the
        account-level ad creative need removing.

        Strictly best-effort and never raises: the caller is already unwinding a real
        failure, and the ORIGINAL error is what the user needs to see (e.g. "this
        WhatsApp number is not linked"). A cleanup problem must never mask it. Anything
        that can't be removed is logged loudly so it can be reconciled by hand.
        """
        if not (campaign_id or creative_id):
            return
        for node_id, label in ((campaign_id, "campaign"), (creative_id, "ad creative")):
            if not node_id:
                continue
            try:
                async with httpx.AsyncClient(timeout=15) as client:
                    resp = await client.delete(
                        f"{self._graph_base}/{node_id}",
                        params={"access_token": self._access_token},
                    )
                data = resp.json()
                if "error" in data:
                    print(f"[MetaAdapter] ORPHANED {label} {node_id} — rollback rejected: "
                          f"{data['error'].get('message')}", flush=True)
                else:
                    print(f"[MetaAdapter] rolled back partial launch: deleted {label} {node_id}", flush=True)
            except Exception as e:
                print(f"[MetaAdapter] ORPHANED {label} {node_id} — rollback failed: {e}", flush=True)

    async def _get_campaign_record(self, campaign_id: str) -> dict:
        record = await self._db[COLLECTION].find_one({"campaign_id": campaign_id})
        if not record:
            raise MetaAPIError(
                f"No stored record for campaign_id={campaign_id} — was it launched via this adapter?"
            )
        return record

    async def fetch_per_ad_spend(self, campaign_id: str) -> list[PerAdSpend]:
        """Current CUMULATIVE spend per ad (matches the interface contract) — feeds
        cap checks / the fairness loop, which already expect a running total."""
        record = await self._get_campaign_record(campaign_id)
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(
                f"{self._graph_base}/{campaign_id}/insights",
                params={
                    "access_token": self._access_token,
                    "level": "ad",
                    "fields": "ad_id,spend",
                    "date_preset": "maximum",
                },
            )
            data = resp.json()
            _raise_for_error(data, "insights fetch")

        now = datetime.now(timezone.utc)
        rows = data.get("data", [])
        if not rows:
            # No delivery yet (e.g. still PAUSED, or too new for insights to report).
            return [PerAdSpend(
                business_id=record["business_id"], ad_id=record["ad_id"],
                campaign_id=campaign_id, platform=Platform.META, spend_ngn=0.0, at=now,
            )]
        return [
            PerAdSpend(
                business_id=record["business_id"],
                ad_id=row.get("ad_id", record["ad_id"]),
                campaign_id=campaign_id,
                platform=Platform.META,
                spend_ngn=float(row.get("spend", 0.0)),
                at=now,
            )
            for row in rows
        ]

    async def get_delivery_estimate(self, targeting: Optional[dict] = None) -> Optional[dict]:
        """Meta's projected audience size for a targeting spec + optimization goal, used
        to show a real reach range on the campaign summary (Tier C). Best-effort: returns
        None on any failure (the summary just omits reach rather than blocking the plan).
        Matched to what a real Click-to-WhatsApp ad optimizes for (CONVERSATIONS). Pass the
        campaign's real `targeting` (geo pins) so the reach reflects the actual audience,
        not all of Nigeria — falls back to country-level if none is given."""
        import json as _json
        targeting = targeting or {"geo_locations": {"countries": ["NG"]}}
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                resp = await client.get(
                    f"{self._graph_base}/act_{self._ad_account_id}/delivery_estimate",
                    params={
                        "access_token": self._access_token,
                        "optimization_goal": "CONVERSATIONS",
                        "targeting_spec": _json.dumps(targeting),
                    },
                )
            data = resp.json()
            if "error" in data:
                print(f"[meta] delivery_estimate error: {data['error'].get('message')}", flush=True)
                return None
            return data
        except Exception as e:
            print(f"[meta] delivery_estimate failed: {e}", flush=True)
            return None

    async def fetch_campaign_summary(self, campaign_id: str) -> dict:
        """One combined snapshot for the campaign-list (management) view — real
        delivery status, reach/impressions, spend, and conversation results/cost,
        pulled from Meta's read API. Uses field expansion to get the campaign's
        status, its ad set's end_time, AND its insights in a SINGLE Graph API
        call instead of three separate round trips — the ad-account-level rate
        limit (Meta's own cap on calls per account, not something we control) is
        shared across every caller of this account, so cutting our call volume
        3x directly reduces how often the list view runs into it. Raises
        MetaAPIError (callers should treat `is_rate_limited` on it as a
        transient "try again shortly", not a hard failure)."""
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(
                f"{self._graph_base}/{campaign_id}",
                params={
                    "access_token": self._access_token,
                    "fields": (
                        "effective_status,"
                        "adsets{end_time},"
                        "ads{effective_status},"
                        "insights.date_preset(maximum){impressions,reach,spend,actions,cost_per_action_type}"
                    ),
                },
            )
            data = resp.json()
            _raise_for_error(data, "campaign summary fetch")

        raw_status = data.get("effective_status", "")
        delivery = _DELIVERY_LABELS.get(raw_status, raw_status.replace("_", " ").title() or "Paused")
        # The campaign switch alone isn't delivery: a campaign that is on with every ad
        # paused spends nothing, and showing it as "Active" read as "still running".
        ad_states = {a.get("effective_status") for a in (data.get("ads") or {}).get("data", [])}
        if raw_status == "ACTIVE" and ad_states and not ad_states & {
                "ACTIVE", "IN_PROCESS", "PENDING_REVIEW", "PREAPPROVED", "WITH_ISSUES"}:
            delivery = "Ad paused"

        adsets = data.get("adsets", {}).get("data", [])
        ends_at = adsets[0].get("end_time") if adsets else None

        insight_rows = data.get("insights", {}).get("data", [])
        row = insight_rows[0] if insight_rows else {}

        def _action_value(rows: list, action_type: str):
            for a in rows:
                if a.get("action_type") == action_type:
                    return float(a.get("value", 0))
            return None

        actions = row.get("actions", [])
        cost_actions = row.get("cost_per_action_type", [])
        conversations_val = _action_value(actions, _CONVERSATION_ACTION_TYPE)
        cost_per_conversation = _action_value(cost_actions, _CONVERSATION_ACTION_TYPE)

        return {
            "delivery": delivery,
            "spend_ngn": float(row.get("spend", 0.0)),
            "impressions": int(row.get("impressions", 0)),
            "reach": int(row.get("reach", 0)),
            "conversations": int(conversations_val) if conversations_val is not None else 0,
            "cost_per_conversation_ngn": cost_per_conversation,
            "ends_at": ends_at,
        }

    async def poll_conversations(self, campaign_id: str) -> list[ConversationDelivered]:
        """Conversations delivered SINCE THE LAST POLL. No live webhook yet (that's
        work-split item 2.4, a separate WhatsApp Cloud API migration) — falls back to
        Meta's own aggregate conversation-started metric, returning only the growth
        since the last call (tracked via last_conversation_count in Mongo) so a
        caller charging the wallet per event never double-charges an already-seen
        conversation. Gives a correct count and total cost, not individual
        per-conversation timestamps."""
        record = await self._get_campaign_record(campaign_id)
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(
                f"{self._graph_base}/{campaign_id}/insights",
                params={
                    "access_token": self._access_token,
                    "fields": "spend,actions",
                    "date_preset": "maximum",
                },
            )
            data = resp.json()
            _raise_for_error(data, "insights fetch (conversations)")

        rows = data.get("data", [])
        if not rows:
            return []
        row = rows[0]
        spend = float(row.get("spend", 0.0))
        total_conversations = 0
        for action in row.get("actions", []):
            if action.get("action_type") == _CONVERSATION_ACTION_TYPE:
                total_conversations = int(float(action.get("value", 0)))
                break

        already_seen = int(record.get("last_conversation_count", 0))
        new_count = max(total_conversations - already_seen, 0)
        if new_count == 0:
            return []

        await self._db[COLLECTION].update_one(
            {"campaign_id": campaign_id},
            {"$set": {"last_conversation_count": total_conversations}},
        )

        cost_per_conversation = (spend / total_conversations) if total_conversations else 0.0
        now = datetime.now(timezone.utc)
        return [
            ConversationDelivered(
                business_id=record["business_id"],
                ad_id=record["ad_id"],
                campaign_id=campaign_id,
                platform=Platform.META,
                at=now,
                charge_ngn=cost_per_conversation,
            )
            for _ in range(new_count)
        ]

    async def pause_ad(self, campaign_id: str, ad_id: str) -> bool:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{self._graph_base}/{ad_id}",
                params={"access_token": self._access_token},
                json={"status": "PAUSED"},
            )
            data = resp.json()
            _raise_for_error(data, "pause ad")
        await self.remember_ad_paused(campaign_id, ad_id, True)
        return bool(data.get("success"))

    async def set_delivery(self, campaign_id: str, active: bool) -> dict:
        """Turn a campaign on or off, from the caller's own campaign-management UI —
        not via Ads Manager. Cascades the SAME status to the campaign, EVERY ad set and
        EVERY ad, since Meta only actually delivers when all three levels are ACTIVE;
        pausing any one of them stops delivery. Going active is the one genuinely
        consequential action in this whole feature — real money can start being
        spent from that point on.

        A campaign testing several ads has several ad sets and ads (adset_ids/ad_ids). Only
        the first of each used to be switched on, so every other ad stayed paused forever
        (found testing on staging 2026-11-15). An ad paused on its own — a losing test ad —
        stays paused when the campaign is switched back on."""
        record = await self._get_campaign_record(campaign_id)
        status = "ACTIVE" if active else "PAUSED"
        held = set(record.get("paused_ad_ids") or []) if active else set()
        adsets = list(dict.fromkeys([*(record.get("adset_ids") or []), record.get("adset_id")]))
        ads = [a for a in dict.fromkeys([*(record.get("ad_ids") or []), record.get("ad_id")]) if a not in held]
        nodes = [(campaign_id, "campaign")] + [(a, "adset") for a in adsets] + [(a, "ad") for a in ads]
        updated: dict[str, bool] = {}
        async with httpx.AsyncClient(timeout=30) as client:
            for node_id, label in nodes:
                if not node_id:
                    continue
                resp = await client.post(
                    f"{self._graph_base}/{node_id}",
                    params={"access_token": self._access_token},
                    json={"status": status},
                )
                data = resp.json()
                _raise_for_error(data, f"{label} status update")
                ok = bool(data.get("success"))
                updated[label] = updated.get(label, True) and ok
        return {"status": status, "updated": updated}

    async def remember_ad_paused(self, campaign_id: str, ad_id: str, paused: bool) -> None:
        """An ad paused (or resumed) on its own, so switching the campaign on respects it."""
        if not ad_id:
            return
        op = "$addToSet" if paused else "$pull"
        await self._db[COLLECTION].update_one({"campaign_id": campaign_id}, {op: {"paused_ad_ids": ad_id}})

    @staticmethod
    def adset_ids_of(record: dict) -> list[str]:
        """Every ad set the campaign runs in — several when it tests several ads."""
        return [a for a in dict.fromkeys([record.get("adset_id"), *(record.get("adset_ids") or [])]) if a]

    async def fetch_adset_schedule(self, campaign_id: str) -> dict:
        """When this campaign runs and what it spends a day — read fresh from Meta.

        `daily_budget` comes back in kobo, like every other Meta money field. A campaign with
        several ad sets spends the SUM of their budgets: reading only the first showed (and
        quoted "keep it running" at) a fraction of the real daily spend.
        """
        record = await self._get_campaign_record(campaign_id)
        adset_ids = self.adset_ids_of(record)
        if not adset_ids:
            raise MetaAPIError(f"campaign {campaign_id} has no ad set recorded")
        reads = []
        async with httpx.AsyncClient(timeout=30) as client:
            for adset_id in adset_ids:
                resp = await client.get(
                    f"{self._graph_base}/{adset_id}",
                    params={"access_token": self._access_token,
                            "fields": "id,status,effective_status,daily_budget,lifetime_budget,"
                                      "start_time,end_time"},
                )
                data = resp.json()
                _raise_for_error(data, "adset schedule read")
                reads.append(data)
        data = reads[0]
        return {
            "adset_id": adset_ids[0],
            "adset_ids": adset_ids,
            "ad_id": record.get("ad_id", ""),
            "status": data.get("status"),
            "effective_status": data.get("effective_status"),
            "daily_ngn": round(sum(float(r.get("daily_budget") or 0) for r in reads) / 100, 2),
            "lifetime_ngn": round(sum(float(r.get("lifetime_budget") or 0) for r in reads) / 100, 2),
            "start_time": data.get("start_time"),
            "end_time": data.get("end_time"),
        }

    async def extend_adset(self, adset_id: str, new_end_time: datetime) -> dict:
        """Push an ad set's end date out, then READ IT BACK.

        Meta answering 200 means accepted, not applied, so the caller is told what Meta
        actually holds afterwards — the same rule the targeting editor follows. This is
        the whole mechanism behind "keep it running": an ad set that has already ended
        resumes delivering once its end_time is in the future again, keeping the
        campaign id, the creative and everything Meta has learned about who responds.
        """
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{self._graph_base}/{adset_id}",
                params={"access_token": self._access_token},
                json={"end_time": new_end_time.isoformat()},
            )
            data = resp.json()
            _raise_for_error(data, "adset extend")
            confirm = await client.get(
                f"{self._graph_base}/{adset_id}",
                params={"access_token": self._access_token, "fields": "id,end_time"},
            )
            confirmed = confirm.json()
            _raise_for_error(confirmed, "adset extend readback")
        return {"end_time": confirmed.get("end_time")}

    async def fetch_adset_targeting(self, campaign_id: str) -> dict:
        """The ad set's CURRENT targeting, read fresh from Meta.

        Never served from our own copy. The whole point of reading it here is that
        somebody may have changed it in Ads Manager since we last looked, and an edit
        built on a stale baseline would quietly overwrite their work (PRD D45/CM17).
        """
        record = await self._get_campaign_record(campaign_id)
        adset_id = record.get("adset_id")
        if not adset_id:
            raise MetaAPIError(f"campaign {campaign_id} has no ad set recorded")
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(
                f"{self._graph_base}/{adset_id}",
                params={"access_token": self._access_token,
                        "fields": "id,name,status,effective_status,targeting"},
            )
            data = resp.json()
            _raise_for_error(data, "adset read")
        return {"adset_id": adset_id, "adset_ids": self.adset_ids_of(record), "status": data.get("status"),
                "effective_status": data.get("effective_status"),
                "targeting": data.get("targeting") or {}}

    async def update_adset_targeting(
        self, adset_id: str, targeting: dict, validate_only: bool = False,
    ) -> dict:
        """Write new targeting to a live ad set, then READ IT BACK.

        Meta answering 200 means the request was accepted, not that the ad set now
        carries what we sent (PRD CM13). So this returns the targeting Meta actually
        holds afterwards and the caller compares — an ack is not evidence.

        `validate_only` asks Meta to check without changing anything. Live-verified
        that this genuinely validates targeting: age_min 5 and an invented interest id
        are both rejected, unlike the creative endpoint which ignores the Instagram
        identity entirely.
        """
        # A live Advantage+ ad set takes age only as a suggestion (see _advantage_age).
        if ((targeting.get("targeting_automation") or {}).get("advantage_audience") == 1):
            targeting = _advantage_age(targeting)
        payload = {"targeting": json.dumps(targeting),
                   "access_token": self._access_token}
        if validate_only:
            payload["execution_options"] = json.dumps(["validate_only"])
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(f"{self._graph_base}/{adset_id}", data=payload)
            data = resp.json()
            _raise_for_error(data, "adset targeting update")
            if validate_only:
                return {"validated": True}

            # Readback. A timeout above raises; a 200 here still has to be proved.
            confirm = await client.get(
                f"{self._graph_base}/{adset_id}",
                params={"access_token": self._access_token, "fields": "id,targeting"},
            )
            confirmed = confirm.json()
            _raise_for_error(confirmed, "adset targeting readback")
        return {"applied": True, "targeting": confirmed.get("targeting") or {}}

    async def delete_campaign(self, campaign_id: str) -> bool:
        """Permanently delete the campaign on Meta's side (cascades to its ad set and
        ad automatically — Meta doesn't require deleting those separately). The Mongo
        record is left in place so it still shows up (as DELETED) if the caller lists
        it again right after; the router removes it from OUR list."""
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.delete(
                f"{self._graph_base}/{campaign_id}",
                params={"access_token": self._access_token},
            )
            data = resp.json()
            _raise_for_error(data, "campaign delete")
        return bool(data.get("success"))
