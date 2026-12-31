import asyncio
import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi import HTTPException
from fastapi.staticfiles import StaticFiles

from app.database import connect_to_mongo, connect_to_sdk_gateway_db
from app.core.config import settings
from app.core import ai_models

# Before any router imports: every OpenAI call goes out in a form the current models accept.
ai_models.install()
from app.middleware.sdk_cors import SdkCorsMiddleware
from app.core.sentry_config import initialize_sentry
from app.agents.social_media_manager.routers.complete_social_manager import router as social_media_router
from app.agents.social_media_manager.routers.video_studio_router import router as video_studio_router
from app.agents.social_media_manager.routers.whatsapp_router import router as whatsapp_router
from app.agents.social_media_manager.routers.x_router import router as x_router
from app.agents.social_media_manager.routers.linkedin_router import router as linkedin_router
from app.agents.social_media_manager.routers.v3_test_router import router as v3_test_router
from app.agents.social_media_manager.routers.v3_toggle_endpoint import router as v3_toggle_router
from app.agents.social_media_manager.routers.custom_visual_guides import router as custom_guides_router
from app.agents.social_media_manager.routers.custom_visual_guides_v2 import router as custom_guides_v2_router
from app.agents.social_media_manager.routers.canvas_editor import router as canvas_editor_router
from app.agents.social_media_manager.routers.jane_router import router as jane_router
from app.agents.visual_engine_v2.routers.visual_engine_v2_router import router as visual_engine_v2_router
from app.agents.content_calendar_v2.routers.content_calendar_v2_router import router as content_calendar_v2_router
from app.routers.auth_router import router as auth_router
from app.routers.billing_router import router as billing_router
from app.routers.notification_router import router as notification_router
from app.routers.notification_channels_router import router as notification_channels_router
from app.routers.bug_report_router import router as bug_report_router
from app.routers.public_forms_router import router as public_forms_router
from app.routers.client_router import router as client_router
from app.routers.workspace_router import router as workspace_router
from app.routers.workspace_member_router import router as workspace_member_router
from app.routers.admin_router import router as admin_router
from app.model_watch.router import router as model_watch_router
from app.image_lab.router import router as image_lab_router
from app.agents.social_media_manager.routers.blog_router import router as blog_router
from app.routers.agency_router import router as agency_router
from app.agents.social_media_manager.routers.sdk_router import router as sdk_router
from app.routers.jane_escalations_router import router as jane_escalations_router
from app.routers.admin_ai_usage_router import router as admin_ai_usage_router
from app.routers.admin_fees_router import router as admin_fees_router
from app.core import ai_usage
from app.middleware.ai_usage_context import AiUsageContextMiddleware

# Initialize Sentry
initialize_sentry()

# Instrument the OpenAI SDK so every AI call app-wide is measured (who, what,
# model, tokens, estimated cost, latency). Installed before any request is
# served; it only ever wraps the call, never changes its behaviour.
ai_usage.install()

# Connect to MongoDB
connect_to_mongo(settings.MONGODB_DB)
connect_to_sdk_gateway_db()

app = FastAPI(
    title="URI Agent — Social Media Manager",
    description="Standalone social media manager agent API",
    version="v1",
    contact={"name": "Uri Fusion", "email": "urifusion@gmail.com"},
    license_info={"name": "MIT License"},
    # In production the interactive docs and full schema were public, handing anyone a
    # map of every route (an API scanner used it in Nov 2026). Staging keeps them.
    docs_url=None if settings.ENV == "Production" else "/docs",
    redoc_url=None if settings.ENV == "Production" else "/redoc",
    openapi_url=None if settings.ENV == "Production" else "/openapi.json",
)


@app.middleware("http")
async def plain_server_errors(request, call_next):
    """An unhandled crash answers with a sentence a person can read, as JSON. Starlette's
    own answer was a bare "Internal Server Error" from outside CORS, so the browser saw
    no CORS headers and the app could only say "Network Error". This sits inside CORS."""
    try:
        return await call_next(request)
    except Exception:
        import traceback
        from app.core.plain_errors import SERVER
        print(f"[PlainError] unhandled on {request.method} {request.url.path}:\n{traceback.format_exc()}",
              flush=True)
        try:  # caught here, so Sentry has to be told
            import sentry_sdk
            sentry_sdk.capture_exception()
        except Exception:
            pass
        return JSONResponse(status_code=500, content={"detail": SERVER})


@app.middleware("http")
async def security_headers(request, call_next):
    """Baseline headers on every API response: HTTPS only, no MIME sniffing, never
    framed. setdefault so a route that deliberately sets its own value keeps it."""
    response = await call_next(request)
    response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return response


@app.on_event("startup")
async def startup_event():
    """
    Initialize billing system on startup
    PRD Section 5: Plan Structure - Seed default subscription tiers
    """
    try:
        from app.services.SubscriptionService import subscription_service
        await subscription_service.initialize_default_tiers()
        print("✅ Subscription tiers initialized successfully")
    except Exception as e:
        print(f"⚠️  Warning: Failed to initialize subscription tiers: {e}")

    # AI usage audit log: ensure its indexes and start the background writer that
    # drains queued OpenAI-call rows into the ai_usage collection.
    try:
        await ai_usage.ensure_indexes()
        asyncio.create_task(ai_usage.drain_loop())
        # Make the default executor carry request context into worker threads, so OpenAI calls
        # made via run_in_executor (incl. scheduled jobs) attribute to the right user/business.
        ai_usage.install_context_executor()
        print("✅ AI usage audit log started")
    except Exception as e:
        print(f"⚠️  Warning: Failed to start AI usage audit log: {e}")

    # Ensure unique email index on users collection (prevents duplicate signups)
    try:
        from app.database import get_db
        db = get_db()
        await db["users"].create_index("email", unique=True)
        print("✅ Unique email index ensured on users collection")
    except Exception as e:
        print(f"⚠️  Warning: Failed to create email index: {e}")

    # Ensure unique sparse index for SDK Gateway developer → user linking
    # (see app/services/SdkDeveloperLinkService.py) — sparse because most
    # users never have this field at all.
    try:
        from app.database import get_db
        db = get_db()
        await db["users"].create_index("sdk_gateway_developer_id", unique=True, sparse=True)
        print("✅ Unique sdk_gateway_developer_id index ensured on users collection")
    except Exception as e:
        print(f"⚠️  Warning: Failed to create sdk_gateway_developer_id index: {e}")

    # One waitlist row per email, even if two signups race.
    try:
        from app.database import get_db
        db = get_db()
        await db["api_waitlist"].create_index("email", unique=True)
        print("✅ Unique email index ensured on api_waitlist collection")
    except Exception as e:
        print(f"⚠️  Warning: Failed to create api_waitlist email index: {e}")

    # Migrate social_connections index: old (user_id, platform, page_id) prevented the same
    # user from connecting the same platform to multiple agency brands. Replace with
    # (user_id, platform, brand_id, page_id) so each brand gets its own isolated connection.
    try:
        from app.database import get_db
        db = get_db()
        existing = await db["social_connections"].index_information()
        if "user_id_1_platform_1_page_id_1" in existing:
            await db["social_connections"].drop_index("user_id_1_platform_1_page_id_1")
            print("✅ Dropped old social_connections unique index (user_id, platform, page_id)")
        await db["social_connections"].create_index(
            [("user_id", 1), ("platform", 1), ("brand_id", 1), ("page_id", 1)],
            unique=True,
            sparse=True,
            name="user_id_1_platform_1_brand_id_1_page_id_1",
        )
        print("✅ social_connections multi-brand index ensured")
    except Exception as e:
        print(f"⚠️  Warning: Failed to migrate social_connections index: {e}")

    # Migrate brand_profiles index: a legacy unique index on user_id alone (from before
    # agencies could own multiple brands) makes creating a second brand for the same
    # owner throw a duplicate-key error at the DB layer — surfaces as "Failed to add
    # brand" with an unhandled 500. Each brand's profile is scoped by brand_id, so
    # user_id must not be unique on its own; keep it as a plain lookup index instead.
    try:
        from app.database import get_db
        db = get_db()
        existing = await db["brand_profiles"].index_information()
        for name, info in existing.items():
            keys = info.get("key", [])
            if info.get("unique") and len(keys) == 1 and keys[0][0] == "user_id":
                await db["brand_profiles"].drop_index(name)
                print(f"✅ Dropped legacy unique brand_profiles index ({name})")
        await db["brand_profiles"].create_index("user_id", unique=False, name="user_id_1_lookup")
        print("✅ brand_profiles multi-brand index ensured")
    except Exception as e:
        print(f"⚠️  Warning: Failed to migrate brand_profiles index: {e}")

    # TTL-expire abandoned Instagram-picker sessions (the customer started
    # connecting Instagram, saw the multi-account picker, then never finished)
    # so pending_instagram_connections doesn't grow unbounded — mirrors the
    # 15-minute window the picker UI itself is expected to be used within.
    try:
        from app.database import get_db
        db = get_db()
        await db["pending_instagram_connections"].create_index(
            "created_at", expireAfterSeconds=900, name="created_at_ttl"
        )
        print("✅ pending_instagram_connections TTL index ensured")
    except Exception as e:
        print(f"⚠️  Warning: Failed to create pending_instagram_connections TTL index: {e}")

    # Connect tickets (complete_social_manager "Connect tickets") are only read within
    # 30 minutes of being made; an hour's TTL clears the rest.
    try:
        from app.database import get_db
        db = get_db()
        await db["connect_intents"].create_index("created_at", expireAfterSeconds=3600, name="created_at_ttl")
        await db["connect_intents"].create_index("intent", name="intent_1")
        print("✅ connect_intents indexes ensured")
    except Exception as e:
        print(f"⚠️  Warning: Failed to create connect_intents indexes: {e}")

    # TTL-expire scheduled-job run claims (app/services/notification_scheduler.py's
    # _try_claim_job_run) — only needed to survive the few-second window across
    # the container's 4 uvicorn workers checking in for the same minute-bucketed
    # job, so a generous 1-day expiry is just cleanup, not functional.
    try:
        from app.database import get_db
        db = get_db()
        await db["scheduled_job_locks"].create_index(
            "claimed_at", expireAfterSeconds=86400, name="claimed_at_ttl"
        )
        print("✅ scheduled_job_locks TTL index ensured")
    except Exception as e:
        print(f"⚠️  Warning: Failed to create scheduled_job_locks TTL index: {e}")

    # TTL-expire per-account publish gates (services/rate_limit.py): one document per connected
    # account holding its lease, minimum gap and any rate-limit pause. `expires_at` is set to a day
    # past the latest of those, so an account's gate disappears once it has been quiet for a day.
    try:
        from app.database import get_db
        db = get_db()
        await db["publish_account_gate"].create_index(
            "expires_at", expireAfterSeconds=0, name="expires_at_ttl"
        )
        print("✅ publish_account_gate TTL index ensured")
    except Exception as e:
        print(f"⚠️  Warning: Failed to create publish_account_gate TTL index: {e}")

    # TTL-expire daily-notification claims (NotificationService._try_claim_
    # daily_notification) — only needed to survive same-day duplicate-send
    # races, so a 2-day expiry is comfortably past its useful life.
    try:
        from app.database import get_db
        db = get_db()
        await db["notification_daily_claims"].create_index(
            "claimed_at", expireAfterSeconds=172800, name="claimed_at_ttl"
        )
        print("✅ notification_daily_claims TTL index ensured")
    except Exception as e:
        print(f"⚠️  Warning: Failed to create notification_daily_claims TTL index: {e}")

    # Jane's website knowledge: its own try, so an index problem can never stop the job worker.
    try:
        from app.database import get_db
        from app.agents.inbox import site_knowledge as _site_knowledge
        await _site_knowledge.ensure_indexes(get_db())
    except Exception as e:
        print(f"⚠️  Warning: website knowledge indexes not created: {e}", flush=True)
    try:
        from app.database import get_db
        from app.agents.inbox import instructions as _instructions
        await _instructions.ensure_indexes(get_db())
    except Exception as e:
        print(f"⚠️  Warning: conversation rule indexes not created: {e}", flush=True)
    try:
        from app.database import get_db
        from app.agents.inbox import ad_context as _ad_context
        await _ad_context.ensure_indexes(get_db())
    except Exception as e:
        print(f"⚠️  Warning: ad wording indexes not created: {e}", flush=True)
    # Durable background jobs (app/jobs): indexes, then this process's worker. Jobs live in
    # Mongo with a lease, so work started before a deploy is picked up by another server.
    try:
        from app.database import get_db
        from app.jobs import queue as _job_queue, worker as _job_worker
        from app.agents.brand_intel import service as _brand_intel
        await _job_queue.ensure_indexes(get_db())
        await _brand_intel.ensure_indexes(get_db())
        _job_worker.register(_brand_intel.JOB_TYPE, _brand_intel.read_site_job)
        from app.agents.competitors import service as _competitors
        await _competitors.ensure_indexes(get_db())
        _job_worker.register(_competitors.JOB_TYPE, _competitors.discovery_job)
        from app.agents.competitors import ads as _competitor_ads
        await _competitor_ads.ensure_indexes(get_db())
        _job_worker.register(_competitor_ads.ANALYSIS_JOB, _competitor_ads.analysis_job)
        _job_worker.register(_competitor_ads.RECREATE_JOB, _competitor_ads.recreate_job)
        from app.agents.jane_ads import ad_previews as _ad_previews
        await _ad_previews.ensure_indexes(get_db())
        _job_worker.register(_ad_previews.JOB, _ad_previews.preview_job)
        from app.agents.jane_ads import google_video as _google_video
        await _google_video.ensure_indexes(get_db())
        _job_worker.start(get_db)
        print("✅ Background job worker started")
    except Exception as e:
        print(f"⚠️  Warning: Failed to start background job worker: {e}")

    # Video jobs run inside one process; this hands the ones a deploy cut short to a live one, which
    # reconnects to their renders instead of paying for them again.
    try:
        from app.agents.social_media_manager.services import video_job_recovery
        video_job_recovery.start()
        print("✅ Video job recovery started")
    except Exception as e:
        print(f"⚠️  Warning: Failed to start video job recovery: {e}")

    # Start notification scheduler (PRD 8: Scheduled Jobs)
    try:
        from app.services.notification_scheduler import start_notification_scheduler
        start_notification_scheduler()
        print("✅ Notification scheduler started")
    except Exception as e:
        print(f"⚠️  Warning: Failed to start notification scheduler: {e}")

    # Onebox delivery: indexes, then the rider tracker (asleep until CHOWDECK_API_KEY is set).
    try:
        from app.database import get_db
        from app.agents.delivery import indexes as _delivery_indexes, service as _delivery
        await _delivery_indexes.ensure_indexes(get_db())
        asyncio.ensure_future(_delivery.run_tracker(get_db))
    except Exception as e:
        print(f"⚠️  Warning: Failed to start delivery tracker: {e}")

    # DocumentDB credential refresher — no-op unless DOCDB_SECRET_ARN is set
    # (only where the cluster has AWS-managed password rotation). See
    # app/services/docdb_credential_refresher.py for why this exists.
    try:
        from app.services.docdb_credential_refresher import start_background_refresher
        asyncio.ensure_future(start_background_refresher())
    except Exception as e:
        print(f"⚠️  Warning: Failed to start DocumentDB credential refresher: {e}")

# CORS
# Use explicit origins only (no allow_origin_regex) — Starlette's elif chain
# guarantees exactly one Access-Control-Allow-Origin header per response.
# allow_credentials=False because auth uses tokens in the Authorization header;
# no cookies are sent cross-origin, so wildcard-incompatibility is irrelevant.
_ALLOWED_ORIGINS = [
    # Local development
    "http://localhost:3000",
    "http://localhost:3001",
    "http://localhost:8080",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:3001",
    # Staging — staging.urisocial.com/app-staging.urisocial.com/api-staging.urisocial.com
    # never actually existed as real DNS records; uri-staging (frontend) and
    # api-social-dev (backend) are the real CNAMEs, confirmed directly against
    # the DNS provider's own record list.
    "https://uri-staging.urisocial.com",
    "https://api-social-dev.urisocial.com",
    # Production
    "https://urisocial.com",
    "https://www.urisocial.com",
    "https://app.urisocial.com",
    "https://api.urisocial.com",
    # SDK Gateway
    "https://sdk-gateway.urisocial.com",
    "https://sdk-gateway-dev.urisocial.com",
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    max_age=3600,
)

# The SDK's public, API-key-authenticated surface (/social-media, /agency,
# /api/v1) needs to be callable from arbitrary third-party developer
# origins the allowlist above can't enumerate — see sdk_cors.py. Registered
# after CORSMiddleware so it wraps outside it (Starlette's add_middleware
# makes the most-recently-added middleware outermost), letting it either
# short-circuit the preflight itself or add its own header only when the
# strict middleware above didn't already authorize the origin.
app.add_middleware(SdkCorsMiddleware)

# Attribute each OpenAI call to the user + feature that triggered it (read by
# app/core/ai_usage.py). Best-effort; never rejects a request.
app.add_middleware(AiUsageContextMiddleware)

# Respect X-Forwarded-For / X-Forwarded-Proto when behind a proxy/load-balancer.
# Import inside a try/except so static analyzers or environments without the
# module won't fail; if available, register the middleware so request.url is
# reconstructed using X-Forwarded-* headers (what Twilio signs).
try:
    from starlette.middleware.proxy_headers import ProxyHeadersMiddleware  # type: ignore

    app.add_middleware(ProxyHeadersMiddleware, trusted_hosts="*")
except Exception:
    # If the environment doesn't expose ProxyHeadersMiddleware, skip it.
    ProxyHeadersMiddleware = None


@app.exception_handler(HTTPException)
def http_exception_handler(request, exc):
    # Many routes raise HTTPException(detail=str(e)), which put Meta's codes, Python's own
    # errors or a provider's JSON on the screen. Technical text is swapped for the plain
    # sentence (app/core/plain_errors.py); the original goes to the logs.
    from app.core.plain_errors import plain_detail
    detail = plain_detail(exc.detail, exc.status_code)
    if detail != exc.detail:
        print(f"[PlainError] {request.method} {request.url.path} {exc.status_code}: {exc.detail}", flush=True)
    return JSONResponse(status_code=exc.status_code, content={"detail": detail},
                        headers=getattr(exc, "headers", None))


app.include_router(
    social_media_router,
    prefix="/social-media",
    tags=["Social Media Manager"],
)

app.include_router(video_studio_router, prefix="/social-media")

# Include auth under /social-media prefix for frontend compatibility
app.include_router(
    auth_router,
    prefix="/social-media",
    tags=["Auth"],
)

# Also mount auth at /auth for backwards compatibility
app.include_router(auth_router)

# Include billing router under /social-media prefix (PRD: Credit-Based Pricing System)
app.include_router(
    billing_router,
    prefix="/social-media",
    tags=["Billing"],
)

# Include notification router under /social-media prefix (PRD: Notification System)
app.include_router(
    notification_router,
    prefix="/social-media",
    tags=["Notifications"],
)

# Brand Playbook notification channels (Slack/Telegram/Push/SMS setup + test)
app.include_router(
    notification_channels_router,
    prefix="/social-media",
    tags=["Notification channels"],
)

# Include bug report router under /social-media prefix
app.include_router(
    bug_report_router,
    prefix="/social-media",
    tags=["Bug Reports"],
)

# Public marketing-site forms (contact + API waitlist) — no login required
app.include_router(public_forms_router)

# Include additional social platform routers
from app.agents.inbox.router import router as inbox_router
from app.agents.inbox.voice_router import router as inbox_voice_router
app.include_router(inbox_router)
app.include_router(model_watch_router)
app.include_router(image_lab_router)
from app.core import image_twin as _image_twin  # noqa: E402
_image_twin.wrap_platform_images()  # Image test: compare finished pictures (only acts while its switch is on)
app.include_router(inbox_voice_router)
from app.agents.inbox.onebox_router import router as inbox_onebox_router
app.include_router(inbox_onebox_router)
from app.agents.inbox.evals.router import router as inbox_evals_router
app.include_router(inbox_evals_router)
from app.agents.inbox.workdesk import router as inbox_desk_router
app.include_router(inbox_desk_router)
from app.agents.catalog.router import router as catalog_router
app.include_router(catalog_router)
from app.agents.orders.router import router as orders_router
app.include_router(orders_router)
from app.agents.checkout.router import router as checkout_router, settings_router as checkout_settings_router, shop_router
app.include_router(checkout_router)
app.include_router(checkout_settings_router)
app.include_router(shop_router)
from app.agents.delivery.router import router as delivery_router
app.include_router(delivery_router)
from app.agents.jane_ads.growth.router import router as jane_ads_growth_router
app.include_router(jane_ads_growth_router)
app.include_router(whatsapp_router)
app.include_router(x_router)
app.include_router(linkedin_router)

# Include V3 testing router (isolated for A/B testing)
app.include_router(v3_test_router, prefix="/social-media", tags=["V3 Testing"])

# Include V3 toggle router (production integration with frontend toggle)
app.include_router(v3_toggle_router, prefix="/social-media", tags=["V3 Production Toggle"])

# Include Blog Generator (Writing DNA + blog generation)
app.include_router(blog_router, prefix="/social-media", tags=["Blog Generator"])

# Include custom visual guides routers
app.include_router(custom_guides_router)  # V1
app.include_router(custom_guides_v2_router)  # V2 - Advanced style transfer

# Include Visual Engine V2 (4-layer compositing system)
app.include_router(visual_engine_v2_router, prefix="/social-media/visual-engine", tags=["Visual Engine V2"])

# Include Content Calendar V2 (30-day content intelligence engine, staging-only —
# see /Users/macintoshhd/.claude/plans/enchanted-wiggling-treehouse.md)
app.include_router(content_calendar_v2_router, prefix="/social-media/content-calendar-v2", tags=["Content Calendar V2"])

# Include Canvas Editor (layered document editing)
app.include_router(canvas_editor_router, prefix="/social-media", tags=["Canvas Editor"])

# Include Jane's First Message (personalized onboarding)
app.include_router(jane_router, prefix="/social-media", tags=["Jane's First Message"])

# Include Agency Accounts (agency layer wrapping Jane) under both paths, same
# dual-mount pattern as auth_router above. Bare /agency/* is what SDK/API-key
# callers and the docs expect (see agency_router.py's own docstring). But the
# dashboard frontend's AgencyService.ts goes through UriHttpClient the same
# way every other social-media-agent call does, which in production actually
# lands on /social-media/agency/* — confirmed via live prod logs showing
# POST /social-media/agency 404ing when only the bare mount existed. Mounting
# bare-only "fixed" the SDK path but silently broke agency creation from the
# dashboard.
app.include_router(agency_router, tags=["Agency"])
app.include_router(agency_router, prefix="/social-media", tags=["Agency"])

# Include SDK router (API key authentication for external developers)
app.include_router(sdk_router, tags=["SDK"])

# Website → Brand Playbook (PRD Workstream 1)
from app.agents.brand_intel.router import router as brand_intel_router
app.include_router(brand_intel_router)
from app.agents.competitors.router import router as competitors_router
app.include_router(competitors_router)
from app.features.router import router as features_router
app.include_router(features_router)
from app.jobs.router import router as jobs_router
app.include_router(jobs_router)

# Include Jane + Ads (decision-engine demo UI at /jane-ads/demo)
from app.agents.jane_ads.router import router as jane_ads_router
app.include_router(jane_ads_router)

# Uri Market Intelligence (PRD v1.0, dev-only while in testing) — social
# listening: collect, classify, score, and surface evidence-backed insights.
# Mock-adapter only for now; real provider adapters register into
# scan_runner.ADAPTER_REGISTRY as they land. Do NOT port this include to
# aws/prod until the feature is ready — see the module's own docstrings for
# current status.
from app.agents.market_intelligence.router import router as market_intelligence_router
app.include_router(market_intelligence_router, tags=["Market Intelligence"])

# Include multi-tenant routers (Enterprise/SDK features)
app.include_router(client_router)
app.include_router(workspace_router)
app.include_router(workspace_member_router)

# Include admin router (admin-only user management)
app.include_router(admin_router, tags=["Admin"])
app.include_router(admin_ai_usage_router)
app.include_router(admin_fees_router)
app.include_router(jane_escalations_router)

# Serve generated images directly from backend (avoids third-party CDN like imgBB)
_BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_STATIC_IMAGES_DIR = os.path.join(_BASE_DIR, "static", "images")
os.makedirs(_STATIC_IMAGES_DIR, exist_ok=True)
app.mount("/static", StaticFiles(directory=os.path.join(_BASE_DIR, "static")), name="static")


@app.get("/")
def read_root() -> dict:
    return {"message": "URI Agent — Social Media Manager API is running"}


@app.get("/health")
def health_check() -> dict:
    return {"status": "ok", "service": "uri-agent"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8080)


@app.on_event("shutdown")
async def stop_job_worker():
    # Stop claiming new jobs; a job cut short here is taken over by another server when its
    # lease runs out.
    try:
        from app.jobs import worker as _job_worker
        _job_worker.stop()
    except Exception:
        pass
