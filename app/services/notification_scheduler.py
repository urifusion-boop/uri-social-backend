"""
Notification Scheduler
Aligned with Notification System PRD V1 — Section 8
+ Subscription Plan Upgrade PRD — Section 8.3

Runs daily batch jobs:
- PRD 8.1: Daily content suggestions (09:00 UTC)
- PRD 8.2: Inactivity reminders (10:00 UTC)
- PRD 8.3: Trial expiry checks (every 6 hours)
- PRD 8.3: Subscription expiry checks (daily at 00:00 UTC)
- WhatsApp daily content push (08:00 UTC / 09:00 WAT)
- Jane + Ads mid-flight monitoring (every 4 hours) — campaign roadmap Tier 4
- Jane + Ads ad-spend billing (hourly) — recoup Meta spend × markup from prepaid wallets
- Publish scheduled content (every 5 minutes)

Note on publish_scheduled_content: an earlier version of this file ran it
via a separate GitHub Actions workflow instead (publish-scheduled-posts.yml)
and deliberately left it out of this scheduler to avoid double-firing. That
workflow is currently disabled (.yml.txt, not .yml — GitHub only runs the
literal extension) on both dev and prod, so this in-process job is what
actually publishes scheduled posts. If that workflow is ever re-enabled,
this job must come back out first, or every post fires from both places
again.
"""
import asyncio
from datetime import datetime
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

_scheduler: BackgroundScheduler = None
_main_loop: asyncio.AbstractEventLoop = None


async def _try_claim_job_run(job_id: str) -> bool:
    """
    Makes a scheduled job's actual work run exactly once per scheduled fire
    time, no matter how many independent schedulers are ticking at once.

    The container runs `uvicorn --workers 4` (see Dockerfile) — four separate
    OS processes, each importing app.main fresh and each calling
    start_notification_scheduler() in its own startup_event(). That's four
    independent APScheduler instances with the identical cron schedule, so
    every job here has always fired 4 times at the same instant (briefly
    more, during a blue/green deploy's old+new task overlap) — this is what
    caused the daily content-idea email to arrive multiple times at once,
    and just as seriously means jane_ads_billing (hourly wallet charges) has
    been quadruple-charging customer wallets on every run, silently, since
    nothing about that job's output looks wrong from a single log line.

    Uses the fire-time-bucketed job id as a Mongo document's _id — the
    collection's unique _id index makes the first insert_one an atomic
    "claim"; every other concurrent caller gets a DuplicateKeyError and
    backs off instead of doing the job's work a second (or fourth) time.
    """
    from app.database import get_db
    from pymongo.errors import DuplicateKeyError

    db = get_db()
    # Minute-precision bucket matches this scheduler's coarsest cron
    # granularity (CronTrigger(minute=...)) — one claim per job per minute.
    lock_id = f"{job_id}:{datetime.utcnow().strftime('%Y-%m-%dT%H:%M')}"
    try:
        await db["scheduled_job_locks"].insert_one({
            "_id": lock_id,
            "job_id": job_id,
            "claimed_at": datetime.utcnow(),
        })
        return True
    except DuplicateKeyError:
        return False


def _run_async(job_id: str, coro_func):
    """Helper to run an async coroutine from a sync APScheduler job.
    Schedules the coroutine on the main event loop so Motor cursors
    (bound to that loop) work correctly. Wraps coro_func with the
    claim check above so only one of the several concurrently-running
    schedulers actually executes it per scheduled fire time.
    """
    async def _guarded():
        if not await _try_claim_job_run(job_id):
            print(f"⏭️  {job_id}: already claimed by another worker for this run, skipping")
            return
        await coro_func()

    if _main_loop is not None and _main_loop.is_running():
        future = asyncio.run_coroutine_threadsafe(_guarded(), _main_loop)
        try:
            future.result(timeout=300)
        except Exception as e:
            print(f"⚠️ Scheduled job failed: {e}")
    else:
        print("⚠️ Main event loop not available — skipping scheduled job")


def _brand_alert_job(job_id: str, fn_name: str):
    """Brand Playbook alerts (app/services/brand_alert_jobs.py) — only brands
    that switched the alert on in their Playbook are notified."""
    async def _run():
        from app.database import get_db
        from app.services import brand_alert_jobs
        result = await getattr(brand_alert_jobs, fn_name)(get_db())
        print(f"🔔 {job_id}: {result}")
    _run_async(job_id, _run)


def _job_google_ads_link_reminders():
    """A day after a Google Ads link request that's still waiting, remind the owner once."""
    async def _run():
        from app.database import get_db
        from app.agents.jane_ads.google_ads_connection import remind_pending_links
        result = await remind_pending_links(get_db())
        print(f"🔔 google_ads_link_reminders: {result}")
    _run_async("google_ads_link_reminders", _run)


def _job_sweep_publish_jobs():
    """Publish jobs whose worker went away mid-publish (a restart) are failed with a clear message
    instead of showing "uploading" forever."""
    async def _run():
        from app.agents.social_media_manager.services import video_publish_service
        marked = await video_publish_service.mark_stale_jobs()
        if marked:
            print(f"🧹 sweep_publish_jobs: marked {marked} interrupted publish job(s) as failed")
    _run_async("sweep_publish_jobs", _run)


def _job_sweep_stuck_images():
    """Images lost when their worker died (or the task was replaced mid-generation) are marked
    failed, so the customer can regenerate instead of watching "Generating image..." forever."""
    async def _run():
        from app.database import get_db
        from app.agents.social_media_manager.services.stuck_image_sweeper import (
            mark_stuck_images, refund_failed_images,
        )
        db = get_db()
        result = await mark_stuck_images(db)
        if result["drafts"]:
            print(f"🧹 sweep_stuck_images: marked {result['drafts']} draft(s) / {result['slides']} slide(s) as failed")
        # Then give back the credits for every failed image (whatever made it fail).
        refunds = await refund_failed_images(db)
        if refunds["credits"]:
            print(f"💸 sweep_stuck_images: refunded {refunds['credits']} credit(s) across {refunds['requests']} request(s) for failed images")
    _run_async("sweep_stuck_images", _run)


def _job_weekly_reports():
    _brand_alert_job("brand_weekly_reports", "run_weekly_reports")


def _job_engagement_spikes():
    _brand_alert_job("brand_engagement_spikes", "run_engagement_spikes")


def _job_calendar_refill():
    _brand_alert_job("brand_calendar_refill", "run_calendar_refill")


def _job_trending_topics():
    _brand_alert_job("brand_trending_topics", "run_trending_topics")


def _job_daily_suggestions():
    from app.services.NotificationService import notification_service
    _run_async("daily_suggestions", notification_service.run_daily_suggestions)


def _job_inactivity_check():
    from app.services.NotificationService import notification_service
    _run_async("inactivity_check", notification_service.run_inactivity_check)


def _job_trial_check():
    from app.services.NotificationService import notification_service
    _run_async("trial_check", notification_service.run_trial_check)


def _job_subscription_expiry():
    """Check and expire subscriptions past their end_date"""
    from app.services.SubscriptionService import subscription_service
    _run_async("subscription_expiry", subscription_service.expire_subscriptions)


def _job_whatsapp_daily_push():
    async def _run():
        from app.database import get_db
        from app.agents.social_media_manager.services.whatsapp_flow_service import WhatsAppFlowService
        db = get_db()
        result = await WhatsAppFlowService.send_daily_push(db)
        print(f"📱 WhatsApp daily push complete: {result}")
    _run_async("whatsapp_daily_push", _run)


def _job_jane_ads_monitoring():
    """Jane + Ads mid-flight monitoring (campaign roadmap Tier 4) — flags
    underperforming campaigns and announces finished ones."""
    async def _run():
        from app.database import get_db
        from app.agents.jane_ads.monitoring import check_active_campaigns
        db = get_db()
        result = await check_active_campaigns(db)
        print(f"📊 Jane Ads monitoring: {result}")
    _run_async("jane_ads_monitoring", _run)


def _job_jane_ads_token_health():
    """Jane + Ads per-brand connection token health (Per-Brand Page Connection
    plan §8) — daily, since a token dying mid-flight is rare but silent otherwise:
    pauses that brand's running campaigns and notifies the owner once."""
    async def _run():
        from app.database import get_db
        from app.agents.jane_ads.ads_connection import run_token_health_check
        db = get_db()
        result = await run_token_health_check(db)
        print(f"🔑 Jane Ads token health: {result}")
    _run_async("jane_ads_token_health", _run)


def _job_whatsapp_number_health():
    """Onebox WhatsApp numbers: daily check with Meta; the owner hears once when one stops working."""
    async def _run():
        from app.database import get_db
        from app.agents.inbox.whatsapp import check_numbers
        result = await check_numbers(get_db())
        print(f"📱 WhatsApp number health: {result}")
    _run_async("whatsapp_number_health", _run)


def _job_inbox_missed_messages():
    """Onebox: answer customers whose message a restart cut off before Jane looked at it."""
    async def _run():
        from app.database import get_db
        from app.agents.inbox.agent import pick_up_missed
        db = get_db()
        await db["inbox_conversations"].create_index([("last_activity_at", -1)], name="recent_activity")
        done = await pick_up_missed(db)
        if done:
            print(f"📨 Onebox: picked up {done} message(s) a restart had cut off")
    _run_async("inbox_missed_messages", _run)


def _job_jane_ads_growth():
    """Growth Intelligence: refresh Meta snapshots, detect, diagnose, recommend, run
    authorised changes and evaluate finished ones."""
    async def _run():
        from app.database import get_db
        from app.agents.jane_ads.growth import engine
        db = get_db()
        result = await engine.run_all(
            db, notify=lambda rec, d, a=None: engine.notify_owner(db, rec, d, a))
        print(f"📈 Jane Ads growth: {result}")
    _run_async("jane_ads_growth", _run)


def _job_jane_ads_billing():
    """Jane + Ads ad-spend billing — recoups real Meta spend (× markup) from each
    customer's prepaid wallet and pauses any campaign whose wallet can no longer
    cover it, so URI never fronts money it can't recoup."""
    async def _run():
        from app.database import get_db
        from app.agents.jane_ads.billing import reconcile_ad_spend_charges
        db = get_db()
        result = await reconcile_ad_spend_charges(db)
        print(f"💳 Jane Ads billing: {result}")
    _run_async("jane_ads_billing", _run)


def _job_video_billing_reaper():
    """Give back credits for video / storyboard runs that a server restart cut short (see
    video_generation_billing.reap_stranded). That part is a no-op while video billing is off.
    Also returns the credits of failed video edits whose refund was missed."""
    async def _run():
        from app.database import get_db
        from app.services.VideoBillingService import refund_missed_production_failures
        try:
            refunded = await refund_missed_production_failures(get_db())
            if refunded:
                print(f"💳 Video edit refunds returned by the sweep: {refunded}")
        except Exception as e:
            print(f"⚠️ Video edit refund sweep failed: {type(e).__name__}: {e}")
        from app.agents.social_media_manager.services import video_generation_billing as billing
        if billing.mode() != "on":
            return
        result = await billing.reap_stranded()
        if result.get("storyboards") or result.get("videos") or result.get("needs_review"):
            print(f"💳 Video billing reaper: {result}")
    _run_async("video_billing_reaper", _run)


def _job_background_jobs_check():
    """Every 15 minutes: alert admins if a background job type is failing a lot or jobs are
    waiting too long to start (app/jobs/monitor.py)."""
    async def _run():
        from app.database import get_db
        from app.jobs import monitor
        found = await monitor.check(get_db())
        if found:
            print(f"🚨 Background jobs: {found}")
    _run_async("background_jobs_check", _run)


def _job_competitor_refresh():
    """Daily: queue a fresh competitor search for brands last searched over a week ago."""
    async def _run():
        from app.database import get_db
        from app.agents.competitors import service as competitors
        queued = await competitors.refresh_due(get_db())
        if queued:
            print(f"🔎 Competitor refresh: queued {queued} brand(s)")
    _run_async("competitor_refresh", _run)


def _job_market_intelligence_scheduled_scans():
    """Uri Market Intelligence scheduled collection (PRD §18) — hourly check
    of active keep_updating topics. Dev-only feature (see the module's own
    docstrings); import-guarded so this job is a silent no-op rather than an
    hourly error log anywhere the market_intelligence package doesn't exist."""
    async def _run():
        try:
            from app.agents.market_intelligence.scheduler import run_scheduled_market_intelligence_scans
        except ImportError:
            return
        from app.database import get_db
        db = get_db()
        result = await run_scheduled_market_intelligence_scans(db)
        print(f"🔎 Market Intelligence scheduled scans: {result}")
    _run_async("market_intelligence_scheduled_scans", _run)


def _job_catalog_expire():
    """Release catalog reservations whose time is up, and hand pending catalog events to subscribers."""
    async def _run():
        from app.agents.catalog import events, reservations
        from app.core.primary_db import primary
        from app.database import get_db
        db = primary(get_db())
        released = await reservations.expire_due(db)
        from app.agents.orders import service as orders
        from app.agents.orders.indexes import ensure_indexes
        await ensure_indexes(db)
        from app.agents.checkout.payments import flow
        await flow.sweep(db)                      # before closing anything: the money may already be here
        from app.agents.checkout import fees, reminders
        await fees.sweep(db)
        await reminders.sweep(db)
        expired = await orders.expire_due(db)
        events.subscribe(fees.heard_event)
        delivered = await events.dispatch_pending(db)
        if released or expired or delivered["delivered"] or delivered["failed"]:
            print(f"📦 Catalog: released {released} expired reservation(s), {expired} unpaid order(s) expired, events {delivered}")
    _run_async("catalog_expire", _run)


def _job_inbox_after_hours():
    """Answer messages that arrived while the business was closed, now that it has opened."""
    async def _run():
        from app.agents.inbox import after_hours
        from app.core.primary_db import primary
        from app.database import get_db
        answered = await after_hours.sweep(primary(get_db()))
        if answered:
            print(f"🌅 Inbox: answered {answered} message(s) held until opening time")
    _run_async("inbox_after_hours", _run)


def _job_catalog_alerts():
    """Tell owners about low stock, empty stock and thin capacity (once a day per alert)."""
    async def _run():
        from app.agents.catalog import alerts
        from app.database import get_db
        sent = await alerts.send_alerts(get_db())
        if sent:
            print(f"📦 Catalog: sent {sent} alert(s)")
    _run_async("catalog_alerts", _run)


def _job_market_intelligence_outbox():
    """Uri Market Intelligence immediate-notification delivery worker (PRD
    §14) — drains queued immediate outbox entries every 15 minutes. Same
    import-guard rationale as the scan job above."""
    async def _run():
        try:
            from app.agents.market_intelligence.notification_delivery import process_outbox
        except ImportError:
            return
        from app.database import get_db
        db = get_db()
        result = await process_outbox(db)
        print(f"📬 Market Intelligence outbox: {result}")
    _run_async("market_intelligence_outbox", _run)


def _job_listening_cycle():
    """Listening Intelligence: collect due markets, read new posts, detect
    signals and write each business's recommendation cards. Hourly tick;
    each market is only collected when its own cadence is due."""
    async def _run():
        try:
            from app.agents.market_intelligence.listening.cycle import run_cycle
        except ImportError:
            return
        from app.database import get_db
        result = await run_cycle(get_db())
        print(f"👂 Listening cycle: markets={len(result.get('markets', []))} cards={result.get('cards')} "
              f"alerts={result.get('alerts')} {result.get('note') or ''}")
    _run_async("listening_cycle", _run)


def _job_market_intelligence_digests():
    """Uri Market Intelligence daily digest delivery (PRD §14) — runs
    hourly and only actually sends for recipients whose configured digest
    hour matches the current hour in their own timezone."""
    async def _run():
        try:
            from app.agents.market_intelligence.notification_delivery import send_daily_digests
        except ImportError:
            return
        from app.database import get_db
        db = get_db()
        result = await send_daily_digests(db)
        print(f"📰 Market Intelligence digests: {result}")
    _run_async("market_intelligence_digests", _run)


def _job_listening_weekly_digest():
    """Listening Intelligence weekly digest (PRD §10) — runs daily; the
    claim is per ISO week, so whichever day's tick gets there first for a
    brand sends it and every later tick that week is a no-op."""
    async def _run():
        try:
            from app.agents.market_intelligence.listening.digest import send_weekly_digests
            from app.agents.market_intelligence.listening.config import get_config
        except ImportError:
            return
        from app.database import get_db
        db = get_db()
        cfg = await get_config(db)
        result = await send_weekly_digests(db, cfg)
        print(f"👂📰 Listening weekly digest: {result}")
    _run_async("listening_weekly_digest", _run)


def _job_market_intelligence_inquiry_expiry():
    """Uri Market Intelligence purchase-inquiry expiry/re-scoring (PRD
    §12) — hourly. An inquiry insight is written once at compose time and
    never revised afterward the way a cluster-backed insight is, so
    nothing else in this codebase keeps an active inquiry's urgency flag
    (or its active status at all, once its 48h window closes) correct as
    wall-clock time moves on. Same import-guard rationale as the other
    Market Intelligence jobs above."""
    async def _run():
        try:
            from app.agents.market_intelligence.insight_expiry import expire_stale_inquiries
        except ImportError:
            return
        from app.database import get_db
        db = get_db()
        result = await expire_stale_inquiries(db)
        print(f"⏳ Market Intelligence inquiry expiry: {result}")
    _run_async("market_intelligence_inquiry_expiry", _run)


def _job_listening_retention():
    """Listening Intelligence retention (PRD §12, §15) — daily. Deletes
    items and readings past the configured retention window; everything
    derived (topic counts, the topic graph, cards) is kept long-term."""
    async def _run():
        try:
            from app.agents.market_intelligence.listening.retention import enforce_retention
            from app.agents.market_intelligence.listening.config import get_config
        except ImportError:
            return
        from app.database import get_db
        db = get_db()
        cfg = await get_config(db)
        result = await enforce_retention(db, cfg)
        print(f"👂🗑️ Listening retention: {result}")
    _run_async("listening_retention", _run)


def _job_model_retirement_check():
    """Monthly: check every AI model we call against OpenAI's and Google's retirement notices
    and email the admins a report (app/model_watch)."""
    async def _run():
        from app.database import get_db
        from app.model_watch import check
        report = await check.run(get_db(), send_email=True)
        print(f"🤖 AI model check: {report['needs_action']} need attention, {report['counts']}")
    _run_async("model_retirement_check", _run)


def _job_publish_scheduled_content():
    async def _run():
        from app.database import get_db
        from app.agents.social_media_manager.services.approval_workflow_service import ApprovalWorkflowService
        db = get_db()
        result = await ApprovalWorkflowService.publish_scheduled_content(db=db)
        published = result.get("published_count", 0)
        errors = result.get("errors", [])
        if published > 0 or errors:
            print(f"📅 Scheduled publish: {published} published, {len(errors)} errors — {errors}")
    _run_async("publish_scheduled_content", _run)


def start_notification_scheduler():
    """Start the APScheduler with all notification batch jobs."""
    global _scheduler, _main_loop

    if _scheduler is not None:
        return

    # Capture main event loop so scheduled jobs can use Motor (which is bound to it)
    try:
        _main_loop = asyncio.get_running_loop()
    except RuntimeError:
        _main_loop = asyncio.get_event_loop()

    _scheduler = BackgroundScheduler(timezone="UTC")

    # misfire_grace_time=None means: if the scheduled time was missed (e.g. server
    # was down or just started after the scheduled hour), DO NOT run the job
    # immediately — wait for the next scheduled occurrence.
    _JOB_DEFAULTS = dict(replace_existing=True, misfire_grace_time=None, coalesce=True)

    # PRD 8.1: Daily content suggestions at 09:00 UTC
    _scheduler.add_job(
        _job_daily_suggestions,
        CronTrigger(hour=9, minute=0),
        id="daily_suggestions",
        **_JOB_DEFAULTS,
    )

    # PRD 8.2: Inactivity reminders at 10:00 UTC
    _scheduler.add_job(
        _job_inactivity_check,
        CronTrigger(hour=10, minute=0),
        id="inactivity_check",
        **_JOB_DEFAULTS,
    )

    # PRD 8.3: Trial expiry checks every 6 hours
    _scheduler.add_job(
        _job_trial_check,
        CronTrigger(hour="*/6", minute=15),
        id="trial_check",
        **_JOB_DEFAULTS,
    )

    # PRD 8.3: Subscription expiry check daily at midnight UTC
    _scheduler.add_job(
        _job_subscription_expiry,
        CronTrigger(hour=0, minute=0),
        id="subscription_expiry",
        **_JOB_DEFAULTS,
    )

    # WhatsApp daily content push at 08:00 UTC (9am WAT)
    _scheduler.add_job(
        _job_whatsapp_daily_push,
        CronTrigger(hour=8, minute=0),
        id="whatsapp_daily_push",
        **_JOB_DEFAULTS,
    )

    # Jane + Ads mid-flight monitoring every 4 hours — ad campaigns move faster
    # than subscription/trial checks, so this runs more often than those.
    _scheduler.add_job(
        _job_jane_ads_monitoring,
        CronTrigger(hour="*/4", minute=30),
        id="jane_ads_monitoring",
        **_JOB_DEFAULTS,
    )

    # Jane + Ads ad-spend billing hourly — recoups real Meta spend from the
    # customer's prepaid wallet and pauses a campaign the moment its wallet can't
    # cover more. Runs more often than monitoring to keep unrecouped spend small.
    _scheduler.add_job(
        _job_jane_ads_billing,
        CronTrigger(minute=0),
        id="jane_ads_billing",
        **_JOB_DEFAULTS,
    )

    # Video credits: every 10 minutes, return credits for runs a restart cut short.
    _scheduler.add_job(
        _job_video_billing_reaper,
        CronTrigger(minute="*/10"),
        id="video_billing_reaper",
        **_JOB_DEFAULTS,
    )

    _scheduler.add_job(
        _job_background_jobs_check,
        CronTrigger(minute="*/15"),
        id="background_jobs_check",
        **_JOB_DEFAULTS,
    )

    _scheduler.add_job(
        _job_competitor_refresh,
        CronTrigger(hour=3, minute=20),
        id="competitor_refresh",
        **_JOB_DEFAULTS,
    )

    # Growth Intelligence hourly, offset from billing so the two don't share Meta's
    # rate limit in the same minute.
    _scheduler.add_job(
        _job_jane_ads_growth,
        CronTrigger(minute=20),
        id="jane_ads_growth",
        **_JOB_DEFAULTS,
    )

    # Jane + Ads per-brand ads connection token health, daily at 06:00 UTC — a
    # dead token doesn't stop a launched campaign from delivering wrong (or
    # spending), so this is a proactive pause+notify, not just a read-time check.
    _scheduler.add_job(
        _job_jane_ads_token_health,
        CronTrigger(hour=6, minute=0),
        id="jane_ads_token_health",
        **_JOB_DEFAULTS,
    )

    # Onebox WhatsApp numbers: 07:00 UTC (08:00 WAT), before the working day starts.
    _scheduler.add_job(
        _job_whatsapp_number_health,
        CronTrigger(hour=7, minute=0),
        id="whatsapp_number_health",
        **_JOB_DEFAULTS,
    )

    # Onebox: a customer whose message a restart cut off is answered within minutes.
    _scheduler.add_job(
        _job_inbox_missed_messages,
        CronTrigger(minute="*/2"),
        id="inbox_missed_messages",
        **_JOB_DEFAULTS,
    )

    # Brand Playbook alerts — each only reaches brands that switched it on.
    # Weekly report: Mondays 08:00 UTC (09:00 WAT).
    _scheduler.add_job(
        _job_weekly_reports,
        CronTrigger(day_of_week="mon", hour=8, minute=0),
        id="brand_weekly_reports",
        **_JOB_DEFAULTS,
    )
    # Engagement spikes: every 6 hours, after analytics have had time to sync.
    _scheduler.add_job(
        _job_engagement_spikes,
        CronTrigger(hour="*/6", minute=40),
        id="brand_engagement_spikes",
        **_JOB_DEFAULTS,
    )
    # Content calendar running out: daily 09:30 UTC.
    _scheduler.add_job(
        _job_calendar_refill,
        CronTrigger(hour=9, minute=30),
        id="brand_calendar_refill",
        **_JOB_DEFAULTS,
    )
    # Trending topics (real Google Trends only): daily 11:00 UTC.
    _scheduler.add_job(
        _job_trending_topics,
        CronTrigger(hour=11, minute=0),
        id="brand_trending_topics",
        **_JOB_DEFAULTS,
    )

    # Publish scheduled content every 5 minutes — see the module docstring:
    # the GH Actions workflow that used to own this is currently disabled,
    # so this in-process job is what actually publishes scheduled posts.
    _scheduler.add_job(
        _job_publish_scheduled_content,
        CronTrigger(minute="*/5"),
        id="publish_scheduled_content",
        **_JOB_DEFAULTS,
    )

    # Uri Market Intelligence scheduled collection (PRD §18) — hourly,
    # offset from the top of the hour. Dev-only feature; import-guarded
    # inside the job itself (see _job_market_intelligence_scheduled_scans).
    _scheduler.add_job(
        _job_market_intelligence_scheduled_scans,
        CronTrigger(minute=20),
        id="market_intelligence_scheduled_scans",
        **_JOB_DEFAULTS,
    )

    _scheduler.add_job(
        _job_catalog_expire,
        CronTrigger(minute="*/5"),
        id="catalog_expire",
        **_JOB_DEFAULTS,
    )
    _scheduler.add_job(
        _job_catalog_alerts,
        CronTrigger(minute=40),
        id="catalog_alerts",
        **_JOB_DEFAULTS,
    )

    # Answer messages held until opening time — every 5 minutes, so a chat that waited overnight is
    # picked up within minutes of the business opening, not left for a person.
    _scheduler.add_job(
        _job_inbox_after_hours,
        CronTrigger(minute="*/5"),
        id="inbox_after_hours",
        **_JOB_DEFAULTS,
    )

    # Uri Market Intelligence immediate-notification delivery (PRD §14) —
    # every 15 minutes, so an "act soon" or qualified-inquiry alert doesn't
    # sit queued for up to an hour. Dev-only; import-guarded.
    _scheduler.add_job(
        _job_market_intelligence_outbox,
        CronTrigger(minute="*/15"),
        id="market_intelligence_outbox",
        **_JOB_DEFAULTS,
    )

    # Uri Market Intelligence daily digests (PRD §14) — hourly; the job
    # itself only sends for recipients whose digest hour matches now.
    # Dev-only; import-guarded.
    _scheduler.add_job(
        _job_market_intelligence_digests,
        CronTrigger(minute=45),
        id="market_intelligence_digests",
        **_JOB_DEFAULTS,
    )

    # Listening Intelligence: hourly tick, per-market cadence decides real work.
    _scheduler.add_job(
        _job_listening_cycle,
        CronTrigger(minute=35),
        id="listening_cycle",
        **_JOB_DEFAULTS,
    )

    # Listening Intelligence weekly digest: daily tick, the weekly claim
    # inside the job itself decides whether anything actually sends.
    _scheduler.add_job(
        _job_listening_weekly_digest,
        CronTrigger(hour=9, minute=10),
        id="listening_weekly_digest",
        **_JOB_DEFAULTS,
    )

    # Uri Market Intelligence purchase-inquiry expiry/re-scoring (PRD §12) —
    # hourly, so the urgent badge and the active list stay correct as
    # inquiries age past their freshness window instead of only being
    # right at the moment they were first composed. Dev-only; import-guarded.
    _scheduler.add_job(
        _job_market_intelligence_inquiry_expiry,
        CronTrigger(minute=55),
        id="market_intelligence_inquiry_expiry",
        **_JOB_DEFAULTS,
    )

    # Listening Intelligence retention: daily, off-peak.
    _scheduler.add_job(
        _job_listening_retention,
        CronTrigger(hour=3, minute=15),
        id="listening_retention",
        **_JOB_DEFAULTS,
    )

    # Google Ads: one reminder when a link request is still waiting a day later.
    _scheduler.add_job(
        _job_google_ads_link_reminders,
        CronTrigger(minute=20),
        id="google_ads_link_reminders",
        **_JOB_DEFAULTS,
    )

    # Confirm that accepted posts actually reached the network.

    # Fail publish jobs whose worker restarted mid-publish, so they don't spin forever.
    _scheduler.add_job(
        _job_sweep_publish_jobs,
        CronTrigger(minute="*/10"),
        id="sweep_publish_jobs",
        **_JOB_DEFAULTS,
    )

    # Fail image generations lost to a worker restart, so drafts don't show "Generating image..." forever.
    _scheduler.add_job(
        _job_sweep_stuck_images,
        CronTrigger(minute="*/5"),
        id="sweep_stuck_images",
        **_JOB_DEFAULTS,
    )

    # AI models: 1st of each month, 07:00 UTC — retirement check and report to the admins.
    _scheduler.add_job(
        _job_model_retirement_check,
        CronTrigger(day=1, hour=7, minute=0),
        id="model_retirement_check",
        **_JOB_DEFAULTS,
    )

    _scheduler.start()
    print(f"📅 Notification scheduler started with {len(_scheduler.get_jobs())} jobs")


def stop_notification_scheduler():
    """Gracefully shut down the scheduler."""
    global _scheduler
    if _scheduler:
        _scheduler.shutdown(wait=False)
        _scheduler = None
