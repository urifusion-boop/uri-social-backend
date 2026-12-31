from pydantic_settings import BaseSettings
from typing import Optional


class Settings(BaseSettings):
    MONGODB_URI: str
    MONGODB_DB: str
    MONGODB_USER: str = ""
    MONGODB_PASSWORD: str = ""
    MONGODB_HOST: str = ""
    # ARN of the DocumentDB-managed master-password secret (set only where the
    # cluster has AWS-managed rotation enabled, e.g. prod). When set, a
    # background task polls this secret and rebuilds the Mongo connection the
    # moment the password changes — the whole point being that a rotation event
    # is a non-event for anyone using the app, instead of an outage discovered
    # only once someone can't log in. See app/services/docdb_credential_refresher.py.
    DOCDB_SECRET_ARN: str = ""
    # The shared OpenAI key. It is also the fallback for every per-feature key
    # below, so the app runs unchanged until the dedicated project keys exist.
    OPENAI_API_KEY: str
    # Per-feature OpenAI keys. Each is EMPTY by default; when a feature has no
    # dedicated key, openai_key_for() falls back to OPENAI_API_KEY. Set them to
    # keys from separate OpenAI *projects* to give each feature its own usage
    # dashboard, rate limit and budget cap. Because dev and prod each read their
    # OWN SSM values, giving dev its own keys also keeps staging spend and rate
    # limits off production — set these per environment, never share a value.
    ADS_OPENAI_API_KEY: str = ""      # ads (jane_ads); also read via openai_key_for("ads")
    OPENAI_KEY_ONEBOX: str = ""       # Jane inbox / customer chat
    OPENAI_KEY_CONTENT: str = ""      # social media manager (posts, carousels, video, voiceover)
    OPENAI_KEY_INTEL: str = ""        # brand + competitor + market intelligence
    OPENAI_KEY_IMAGE: str = ""        # all image generation/edit (image_lab, visual engine)
    # Org ADMIN key (sk-admin-...), read-only use: lets the admin AI Usage page pull
    # billed spend across EVERY OpenAI project (uri-social features, Shiplog, …) from
    # OpenAI's Costs API. Empty → that cross-project section is simply hidden.
    OPENAI_ADMIN_KEY: str = ""
    AUTHJWT_SECRET_KEY: str

    # Shared secret between the SDK Gateway and this backend for internal
    # service-to-service trust (see app/middleware/sdk_gateway_auth.py).
    # Left empty by default so an unconfigured deployment fails closed
    # (no value can ever match an empty secret) rather than trusting a
    # guessable default.
    SDK_GATEWAY_INTERNAL_SECRET: str = ""

    # URI microservices
    URI_GATEWAY_BASE_API_URL: str
    URI_BACKEND_BASE_URL: str
    URI_TRANSACTIONS_BASE_URL: str = ""
    URI_TASK_MANAGER_BASE_URL: str = ""
    URI_BACKEND_USER_DETAILS: str = ""
    URI_CLIENT_ID: str = ""
    URI_CLIENT_SECRET: str = ""

    # Social platforms
    FACEBOOK_API_VERSION: str = "v21.0"
    # Instagram Audio API (music on Reels): Meta documents it on a newer Graph version than the rest of our calls.
    INSTAGRAM_AUDIO_API_VERSION: str = "v22.0"
    META_API_KEY: str = ""
    META_APP_ID: str = ""
    META_APP_SECRET: str = ""
    # WhatsApp in the unified inbox: the Embedded Signup configuration (Facebook Login
    # for Business) the "Connect WhatsApp" popup uses, and, for numbers in URI's own
    # business portfolios, a system-user token with the WhatsApp permissions.
    WHATSAPP_EMBEDDED_SIGNUP_CONFIG_ID: str = ""
    WHATSAPP_SYSTEM_TOKEN: str = ""
    META_SYSTEM_TOKEN: str = ""
    # The string Meta echoes back during the webhook subscription handshake. Ours to
    # choose; it only proves the endpoint is the one we configured. Event authenticity
    # comes from the X-Hub-Signature-256 HMAC, not from this.
    META_WEBHOOK_VERIFY_TOKEN: str = ""
    # URI's own Meta Business Manager id — owned by Ibukun. Until this is set,
    # the ads page-connect flow still runs and stores the page token; only the
    # final "grant URI's Business Manager ADVERTISE access" step is skipped.
    META_BUSINESS_MANAGER_ID: str = ""
    # The BM system user that actually creates the ads. Sharing a client's Page with
    # the business is NOT enough — a system user does not inherit Page access from
    # the business, so each Page must also be assigned to this user or ad-creative
    # creation fails with "Missing Page permission ... Advertiser role or higher".
    # Must be the APP-SCOPED id (what GET /me returns using the system user's own
    # token), not the business-scoped id shown in Business Settings > Users > System
    # users — /{page}/assigned_users rejects the latter with "(#100) Param user does
    # not accept global user IDs. Pass an app-scoped ID instead."
    META_ADS_SYSTEM_USER_ID: str = ""
    # Numeric id only, no "act_" prefix (the Marketing API adds that itself).
    META_AD_ACCOUNT_ID: str = ""
    # Working credential for real ad-account calls. Now a SYSTEM USER token for the
    # "Jane" system user (META_ADS_SYSTEM_USER_ID) — it does not expire, so the
    # manual 60-day refresh the old user token needed no longer applies. Scopes:
    # ads_management, business_management, pages_show_list, pages_read_engagement,
    # pages_manage_ads. This is URI's OWN token, used to run every ad-account write
    # for every brand. It has no instagram_basic, so it cannot READ IG metadata via
    # the Graph API — but that does not affect delivery: Meta resolves the IG
    # identity from the Page, and IG placements do serve (confirmed in insights).
    META_ADS_ACCESS_TOKEN: str = ""
    # URI's own Facebook Page — every brand's ads run from this one Page (the
    # intended architecture: what distinguishes one brand's ads from another's is
    # the WhatsApp number leads land in and the creative, never a separate Page
    # identity). Must be a Page URI's Business Manager actually has ADVERTISE
    # access to (ads_connection.py's business_manager_shared tracks this per any
    # per-brand Page a client separately connects, but this shared Page's own
    # access has to be confirmed manually in Meta Business Settings).
    META_ADS_PAGE_ID: str = ""

    # Instagram Business Login (separate app credentials from the Instagram product)
    INSTAGRAM_APP_ID: str = ""
    INSTAGRAM_APP_SECRET: str = ""


    # X (Twitter) OAuth 1.0a — direct posting
    X_API_KEY: Optional[str] = None         # Consumer Key
    X_API_SECRET: Optional[str] = None      # Consumer Secret
    X_OAUTH_CALLBACK_URL: Optional[str] = None  # Public backend URL, e.g. https://api.yourdomain.com/x/callback

    # LinkedIn OAuth 2.0 — direct posting
    LINKEDIN_CLIENT_ID: Optional[str] = None
    LINKEDIN_CLIENT_SECRET: Optional[str] = None
    LINKEDIN_OAUTH_CALLBACK_URL: Optional[str] = None  # e.g. https://api.yourdomain.com/linkedin/callback

    # imgBB
    IMGBB_API_KEY: Optional[str] = None

    # Google Gemini (Nano Banana 2 image generation)
    GOOGLE_GEMINI_API_KEY: Optional[str] = None
    # Seedream 5.5 through OpenRouter (app/core/seedream.py). Empty: the key is read from SSM instead
    # (OPENROUTER_API_KEY_PARAM), and with neither Seedream is never called.
    OPENROUTER_API_KEY: str = ""
    # SSM parameter holding the OpenRouter key, read with the task role. Empty: on staging
    # (APP_ENV=development) /uri/social-backend/dev/OPENROUTER_API_KEY, elsewhere none.
    OPENROUTER_API_KEY_PARAM: str = ""
    # Admin "Image test" page (app/image_lab): most runs a day across all admins. Each GPT picture costs
    # about 4-6 cents of OpenAI credit, each Seedream picture about 2-4 cents of OpenRouter credit.
    IMAGE_LAB_DAILY_LIMIT: int = 40

    # Apify — Market Intelligence (social listening) collection actors
    APIFY_API_TOKEN: Optional[str] = None

    # fal.ai image/video generation
    FAL_API_KEY: Optional[str] = None

    # YarnGPT hosted text-to-speech API (https://yarngpt.ai/api-docs) for Nigerian-voice talking
    # videos. The key comes from the Account page at yarngpt.ai. Unset = the older voice-cloning
    # path is used for those voices, exactly as before.
    YARNGPT_API_URL: str = "https://api.yarngpt.ai"
    YARNGPT_API_KEY: Optional[str] = None

    # Pexels stock video API (b-roll fetch for video production)
    PEXELS_API_KEY: Optional[str] = None

    # Cloudinary (cleaned video + b-roll hosting for Shotstack rendering)
    CLOUDINARY_CLOUD_NAME: Optional[str] = None
    CLOUDINARY_API_KEY: Optional[str] = None
    CLOUDINARY_API_SECRET: Optional[str] = None

    # Google OAuth (Sign in with Google)
    GOOGLE_CLIENT_ID: Optional[str] = None
    GOOGLE_CLIENT_SECRET: Optional[str] = None

    # Google Ads (Jane + Ads Google adapter) — a DEDICATED OAuth client, deliberately
    # separate from GOOGLE_CLIENT_ID/SECRET above (that pair is Sign-in-with-Google
    # only: a one-shot code->token->userinfo exchange with no refresh-token persistence,
    # almost certainly the wrong Google Cloud project/consent scope for the Ads API).
    # See app/agents/jane_ads/google_ads_connection.py.
    GOOGLE_ADS_CLIENT_ID: str = ""
    GOOGLE_ADS_CLIENT_SECRET: str = ""
    # Issued once per Manager Account (MCC), starts at Test Account Access tier until
    # Basic Access is approved.
    GOOGLE_ADS_DEVELOPER_TOKEN: str = ""
    # URI's own Manager Account (MCC) customer id, digits only, no dashes — the account
    # manager-link requests originate FROM and client accounts get created UNDER.
    # Analogous to META_BUSINESS_MANAGER_ID, NOT to META_AD_ACCOUNT_ID/META_ADS_PAGE_ID:
    # there is deliberately no "default ad account" setting here and never should be —
    # every real call operates against a specific brand's own customer_id, resolved
    # per-brand via google_ads_connection.resolve_customer_id_for_launch(), never a
    # shared/default one (see tests/test_jane_ads_google_no_fallback_account.py, which
    # fails the build if a shared- or default-account-shaped Google Ads setting ever
    # appears anywhere in the codebase — Meta's own META_ADS_PAGE_ID shared-fallback
    # is the exact mistake this guards against repeating).
    GOOGLE_ADS_MCC_CUSTOMER_ID: str = ""
    # v17 sunset 2025-06-04 (Google Ads API versions live ~1 year) — every request
    # against it now 404s at Google's edge with a generic HTML error page instead of
    # a JSON API error, which is what actually broke create-account/link-existing on
    # staging. Bump this periodically; check developers.google.com/google-ads/api/docs/sunset-dates.
    GOOGLE_ADS_API_VERSION: str = "v24"
    # Has Google verified URI's OAuth app for the Google Ads scope? Until it has,
    # "Continue with Google" shows Google's red "hasn't verified this app" screen
    # to everyone, so the app leads with the Customer ID route and warns about the
    # screen instead of sending people into it cold. Set to true once Google's
    # verification is approved (Google Cloud → OAuth consent screen).
    GOOGLE_ADS_OAUTH_VERIFIED: bool = False

    # TikTok Marketing API (Jane + Ads, Phase 1 — see app/agents/jane_ads/adapters/tiktok.py)
    # Unlike Meta/Google, Phase 1 does NOT run ads from the brand's own TikTok presence
    # (that's Spark Ads, which needs a manual per-video authorization code from the
    # creator — no OAuth path exists for it). Every brand's video ad is uploaded to and
    # launched from this one shared URI-owned advertiser account instead — the same
    # already-established pattern META_ADS_PAGE_ID uses for Meta, just made explicit
    # here from the start rather than growing into it.
    TIKTOK_ADS_ADVERTISER_ID: str = ""
    TIKTOK_ADS_ACCESS_TOKEN: str = ""
    # The Marketing API app's own id/secret (portal: App Detail > Basic Information),
    # NOT the advertiser_id/access_token above — these authenticate the APP for the
    # one-time admin OAuth code exchange (GET /jane-ads/tiktok-ads/admin/connect/*),
    # which is what actually produces the TIKTOK_ADS_ACCESS_TOKEN/ADVERTISER_ID pair.
    TIKTOK_ADS_APP_ID: str = ""
    TIKTOK_ADS_APP_SECRET: str = ""
    TIKTOK_ADS_API_VERSION: str = "v1.3"
    # Confirmed live (2026-08-26) against a Sandbox Ad Account: sandbox tokens
    # 401/permission-error against the production host below and only work
    # against sandbox-ads.tiktok.com — a real host split TikTok doesn't
    # document clearly. Override to "https://sandbox-ads.tiktok.com" in
    # .env.staging while testing against a Sandbox Ad Account; leave unset
    # (production default) once TIKTOK_ADS_ADVERTISER_ID is a real, funded
    # account.
    TIKTOK_ADS_API_BASE: str = "https://business-api.tiktok.com"

    # TikTok Login Kit + Content Posting API — the "urisocial" app's own
    # credentials, distinct from TIKTOK_ADS_* above (a separate TikTok product/
    # app entirely). Powers direct organic posting (FILE_UPLOAD mode — no
    # domain verification needed, unlike PULL_FROM_URL). See
    # app/agents/social_media_manager/services/tiktok_direct_service.py.
    TIKTOK_APP_CLIENT_KEY: str = ""
    TIKTOK_APP_CLIENT_SECRET: str = ""

    # SQUAD Payment Gateway (PRD Section 6.2: Payment Integration)
    # Production: Always use live mode for real payments
    SQUAD_MODE: str = "live"  # Options: "sandbox" or "live"

    # Sandbox credentials (for testing)
    SQUAD_SANDBOX_SECRET_KEY: Optional[str] = None
    SQUAD_SANDBOX_PUBLIC_KEY: Optional[str] = None

    # Uri's 2% is owed on sales confirmed from this day (YYYY-MM-DD). Empty: not charged, except on staging.
    URI_FEES_FROM: str = ""

    # Live credentials (for production)
    SQUAD_LIVE_SECRET_KEY: Optional[str] = None
    SQUAD_LIVE_PUBLIC_KEY: Optional[str] = None

    # Ad-wallet credentials — a SEPARATE Squad merchant ("Uri Social Ads") from the
    # one subscriptions are paid into. Ad money is client money being held to spend on
    # their behalf; settling it into the same account as Uri's own subscription revenue
    # makes the two indistinguishable at the bank and in Squad's own dashboard.
    #
    # Unset falls back to the shared live keys, which is the behaviour every existing
    # environment already has — so adding these changes nothing until they are set.
    SQUAD_ADS_LIVE_SECRET_KEY: Optional[str] = None
    SQUAD_ADS_LIVE_PUBLIC_KEY: Optional[str] = None

    # Webhook secret (same for both modes)
    SQUAD_WEBHOOK_SECRET: Optional[str] = None
    SQUAD_CALLBACK_URL: str = "https://www.urisocial.com/checkout/callback"

    # Which company checkout payments go through: "squad" (default, unchanged) or "paystack". Paystack
    # splits each payment at the bank, sending Uri's cut straight to Uri's own account and the rest to the
    # shop, so nothing has to be collected together and settled afterwards. Switch one environment at a
    # time; Squad keeps working until this is changed.
    PAYMENTS_PROVIDER: str = "squad"
    # Paystack keys decide the mode by themselves: sk_test_... takes test money, sk_live_... takes real money.
    # Empty = Paystack stays unavailable (the selector falls back to nothing, so payments are simply off).
    PAYSTACK_SECRET_KEY: Optional[str] = None
    PAYSTACK_PUBLIC_KEY: Optional[str] = None

    # Onebox delivery through Uri's own Chowdeck Relay account. Empty key = delivery stays off (the
    # endpoints answer 503 and the tracker sleeps). Prices are kobo; the margin is added on top of
    # Chowdeck's price before it is charged to the business's prepaid delivery balance.
    CHOWDECK_API_KEY: str = ""
    CHOWDECK_BASE_URL: str = "https://api.chowdeck.com"
    DELIVERY_MARGIN_PCT: float = 10
    DELIVERY_MIN_TOPUP_NGN: int = 2000
    DELIVERY_WALLET_ALERT_NGN: int = 20000
    CHOWDECK_WEBHOOK_SECRET: str = ""      # from Chowdeck's dashboard; when set, webhook calls must be signed with it

    # SSL (optional for local dev)
    SSL_KEY_PATH: str = ""
    SSL_CERT_PATH: str = ""

    # Env flags
    ENV: str = "Development"
    # Shared secrets for machine-to-machine endpoints. Empty = the endpoints refuse every
    # caller (see app/core/shared_secret.py); set them in SSM to enable a caller.
    CRON_SECRET: str = ""
    INTERNAL_SERVICE_SECRET: str = ""
    DEV_ENV: str = "Development"
    WEB_APP_URL: str = ""

    # Public-facing API base URL used for OAuth callbacks (must be reachable by browsers)
    # e.g. https://api-staging.urisocial.com  or  http://localhost:9003
    PUBLIC_API_URL: str = ""

    # Video editing — path to royalty-free music library on the server
    # Expected layout: {MUSIC_LIBRARY_PATH}/{mood}/*.mp3  e.g. /opt/uri-music/upbeat/track1.mp3
    # Leave empty to skip background music (pipeline still runs, just without audio overlay)
    MUSIC_LIBRARY_PATH: str = ""

    # Pixabay API key — retained in config but Pixabay has no public music API
    PIXABAY_API_KEY: Optional[str] = None

    # Jamendo client ID — used to fetch CC-licensed background music by mood
    # Default is Jamendo's public demo key (works immediately, rate-limited)
    # Register a free production key at https://devportal.jamendo.com/
    JAMENDO_CLIENT_ID: str = "b6747d04"

    # ── Video Polish — Clipping API (PRD §4) ─────────────────────────────
    # Sign up at https://reap.video to get your API key (entry tier, REST API available)
    # Phase 0: test Reap, OpusClip, and Vizard on Nigerian footage before committing
    REAP_API_KEY: Optional[str] = None

    # ── Video Production — Render Engine ─────────────────────────────────
    SHOTSTACK_API_KEY: Optional[str] = None
    SUBMAGIC_API_KEY: Optional[str] = None
    ZAPCAP_API_KEY: Optional[str] = None
    OPUSCLIP_API_KEY: Optional[str] = None   # Phase 0 testing only
    VIZARD_API_KEY: Optional[str] = None      # Phase 0 testing only

    # ── Video Editing Billing PRD — default rate, overridden at runtime by
    # platform_settings once an admin sets one (see VideoBillingService.get_video_edit_rate) ──
    VIDEO_EDIT_CREDITS_PER_MINUTE: int = 4
    # Comma-separated allowlist gating PATCH /video-editing/pricing. Empty = nobody can change it.
    BILLING_ADMIN_EMAILS: str = ""
    # Comma-separated allowlist gating the /admin/* user-management router (view all
    # users, adjust credits/trial). Defaults to the same email the frontend's
    # AdminService.isAdmin() already hardcodes, so this matches today's real
    # security posture rather than silently locking everyone out until a .env
    # change ships — extend via env var for additional admins, never widen this
    # default to something guessable.
    ADMIN_EMAILS: str = "urisocialingsight@gmail.com,ujahnaomi104@gmail.com"
    # Set to 'reap' | 'opusclip' | 'vizard' after Phase 0 Pidgin test picks a winner
    CLIPPING_API_PROVIDER: str = "reap"

    # Video Editing Billing PRD §4: credits charged per billable minute of
    # final video edited (rounded up to the next full minute). Configurable
    # via env var rather than hard-coded in the billing logic.
    VIDEO_EDIT_CREDITS_PER_MINUTE: int = 4

    # Credits for AI video generation (see video_generation_billing.py). off = free, as before;
    # shadow = record what would be charged without charging; on = charge. Prices: video_pricing.py.
    VIDEO_GENERATION_BILLING_MODE: str = "off"
    # Credits for an ad's images by style: off | shadow | on (see jane_ads/ad_image_billing.py).
    AD_IMAGE_BILLING_MODE: str = "shadow"
    # Which model each tier of job uses (see app/core/ai_models.py). Change with an env/SSM value,
    # no deploy. gpt-6-luna is OpenAI's named replacement for gpt-4o, gpt-4o-mini and gpt-4.1
    # (retired 14 Jan 2027); gpt-6.2-sol replaces gpt-5 (retired 11 Dec 2026).
    AI_MODEL_SMALL: str = "gpt-6-luna"
    AI_MODEL_WRITER: str = "gpt-6-luna"
    AI_MODEL_DEEP: str = "gpt-6.2-sol"
    # Image models (gpt-image-2 retires 10 Feb 2027). Edits that must keep a product photo or logo
    # exactly as given use Sunburst, OpenAI's precise editor; fresh images use Flare, same price
    # and quality on our tests but 2-3x faster.
    AI_IMAGE_MODEL_EDIT: str = "gpt-image-2.6-sunburst"
    AI_IMAGE_MODEL_GENERATE: str = "gpt-image-2.6-flare"
    # Jane's inbox models (no deploy needed to change them: set the env/SSM value). Labels are a
    # cheap call; replies are what customers read, so they get the smarter model, and a reply the
    # first model isn't sure of gets one more try on the escalation model before a person is asked.
    INBOX_CLASSIFY_MODEL: str = "gpt-6-luna"
    INBOX_REPLY_MODEL: str = "gpt-6-luna"
    INBOX_ESCALATE_MODEL: str = "gpt-6.2-sol"
    # Thinking effort for all three. Staging check 2026-12-05 (132 cases, 2 runs each): "medium"
    # passed 95.1% vs 92.8% on "low" and 94.0% for the old gpt-5.6-luna/gpt-5.4, at about the same
    # cost as "low" (~45% less than the old models).
    INBOX_REASONING_EFFORT: str = "medium"

    # jane-whatsapp-reply — shared secret this backend presents (as
    # X-Internal-Service) when proxying support-team requests to jane's own
    # /internal/* endpoints (see app/services/JaneEscalationClient.py). Must match
    # jane-whatsapp-reply's own JANE_WA_INTERNAL_SECRET exactly. Empty by default
    # so an unconfigured deployment fails closed on jane's side, same reasoning as
    # SDK_GATEWAY_INTERNAL_SECRET above.
    JANE_WA_INTERNAL_SECRET: str = ""
    JANE_WA_BASE_URL: str = "https://jane-whatsapp.urisocial.com"

    # Bypass flags for local development
    # VSG-01's composited ad formats (Us vs Them, Borrowed Interface, Problem/Solution)
    # are typographic layouts DRAWN by the ad_formats library, not images from the
    # content engine normal posts use. Off by default: the drawn output was reported as
    # visually poor next to the generated imagery, so ads fall through to
    # generate_ad_image() as before. Flip to true to put the format library back in
    # front — nothing about it is removed, only skipped (see creative.py step 10).
    JANE_ADS_VSG01_ENABLED: bool = False
    BYPASS_SUBSCRIPTION_CHECK: bool = False
    BYPASS_FEATURE_LIMIT_CHECK: bool = False
    LOCAL_DEV_MODE: bool = False

    # Twilio (WhatsApp)
    TWILIO_ACCOUNT_SID: str = ""
    TWILIO_AUTH_TOKEN: str = ""
    TWILIO_WHATSAPP_FROM: str = ""  # e.g. whatsapp:+14155238886
    # Brand Playbook notifications (app/services/notification_channels.py)
    TWILIO_WHATSAPP_NOTIFY_TEMPLATE_SID: str = ""  # approved template, {{1}}=title {{2}}=message
    TWILIO_SMS_FROM: str = ""                      # SMS sender number, e.g. +15005550006
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_BOT_USERNAME: str = ""                # without @, for the "Connect Telegram" link
    TELEGRAM_WEBHOOK_SECRET: str = ""              # checked on every Telegram webhook call
    VAPID_PUBLIC_KEY: str = ""                     # Web Push
    VAPID_PRIVATE_KEY: str = ""
    VAPID_SUBJECT: str = ""                        # e.g. mailto:support@urisocial.com

    # Email (SMTP) — Notification System PRD
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM_EMAIL: str = "noreply@urisocial.com"
    SMTP_FROM_NAME: str = "URI Social"
    SMTP_USE_TLS: bool = True
    ADMIN_NOTIFICATION_EMAIL: str = ""
    # Comma-separated emails allowed to see the Jane Ads admin billing report
    # (all-users ad spend / margin). Overridable by the env var of the same name;
    # the default seeds the current admins so the report works without server config.
    JANE_ADS_ADMIN_EMAILS: str = "shorekoya@gmail.com,urisocialingsight@gmail.com"
    # Comma-separated emails with global admin access (admin_router.py) — the
    # bootstrap allowlist, always valid regardless of DB state. A user's own
    # is_admin Mongo flag (grantable from the admin UI itself) is the other,
    # DB-driven path in; either grants access. Ported from aws/prod, which
    # never had this env var either — same default-seed convention as
    # JANE_ADS_ADMIN_EMAILS above, so the panel works without server config.
    ADMIN_EMAILS: str = "urisocialingsight@gmail.com,ujahnaomi104@gmail.com"
    # Comma-separated emails that receive platform-wide operational alerts
    # (app/services/platform_alerts.py) — infrastructure/account failures
    # like the OpenAI account running out of credit, not per-user issues.
    # Deliberately separate from ADMIN_EMAILS: that list also grants
    # admin-panel API access, which is a different, bigger decision than
    # "should this address get notified when something breaks."
    PLATFORM_ALERT_EMAILS: str = "hello@urisocial.com,urisocialingsight@gmail.com,urifusion@gmail.com"
    # Comma-separated emails told about every in-app bug report (bug_report_router.py). Empty = nobody.
    BUG_REPORT_EMAILS: str = "urifusion@gmail.com"

    # Sentry (optional)
    SENTRY_DSN: Optional[str] = None

    # PostHog
    POSTHOG_API_KEY: str = ""
    POSTHOG_HOST: str = "https://us.i.posthog.com"

    # Feature → its dedicated-key field. Unlisted/empty features fall back to the
    # shared OPENAI_API_KEY. Keep these names in step with ai_usage._key_label().
    _OPENAI_FEATURE_KEYS = {
        "onebox": "OPENAI_KEY_ONEBOX",
        "content": "OPENAI_KEY_CONTENT",
        "ads": "ADS_OPENAI_API_KEY",
        "intel": "OPENAI_KEY_INTEL",
        "image": "OPENAI_KEY_IMAGE",
    }

    def openai_key_for(self, feature: str) -> str:
        """The OpenAI key a feature should use. Returns the feature's dedicated key
        when one is set, otherwise the shared OPENAI_API_KEY — so call sites can move
        onto this now and the split goes live per feature, per environment, purely by
        filling in SSM. Features: onebox, content, ads, intel, image."""
        field = self._OPENAI_FEATURE_KEYS.get(feature)
        value = (getattr(self, field, "") if field else "") or ""
        return value.strip() or self.OPENAI_API_KEY

    @property
    def jane_ads_openai_key(self) -> str:
        """The OpenAI key Jane + Ads uses — its own dedicated key when set, otherwise
        the shared one. Kept for back-compat; equivalent to openai_key_for("ads")."""
        return self.openai_key_for("ads")

    # SDK Gateway Database (for API key authentication only)
    SDK_GATEWAY_MONGODB_URI: Optional[str] = None
    SDK_GATEWAY_DB: str = "sdk-gateway"
    class Config:
        env_file = ".env"
        extra = "ignore"


settings = Settings()

