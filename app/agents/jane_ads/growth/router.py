"""
Growth Intelligence endpoints (PRD §8). Everything is scoped to the caller's active
brand: a campaign id from another brand is a 404, never a peek.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.ai_credit import unavailable_message
from app.dependencies import get_active_brand_context, get_db_dependency


def _jwt():
    from app.core.auth_bearer import JWTBearer
    return JWTBearer()

from . import actions as act
from . import creative, engine, evaluate, forecast, leads, metrics
from . import policy as pol
from . import stages
from .detect import totals_for_ui


from app.core.plain_errors import plain as _plain_text


def _plain(e: Exception) -> str:
    print(f"[Growth] {type(e).__name__}: {e}", flush=True)
    return _plain_text(str(e), 502)

router = APIRouter(prefix="/jane-ads/growth", tags=["Jane + Ads — Growth Intelligence"])


def _brand(ctx: dict) -> str:
    return ctx.get("brand_id") or ""


async def _can_change(db, ctx: dict) -> bool:
    """Policy and automation are admin decisions: a solo workspace's owner, or an
    agency admin for an agency brand."""
    if not ctx.get("agency_id"):
        return True
    try:
        from app.services.AgencyService import AgencyService
        return bool(await AgencyService.is_agency_admin(ctx.get("user_id", ""), ctx["agency_id"], db))
    except Exception:
        return False


async def _campaign(db, brand: str, campaign_id: str) -> dict:
    record = await engine.find_campaign(db, campaign_id)
    if not record or record.get("brand_id") != brand:
        raise HTTPException(status_code=404, detail="Campaign not found")
    return record


def _adapter(db, record: Optional[dict] = None):
    adapter = engine.adapter_for_record(db, record) if record else engine.adapter_for(db)
    if adapter is None:
        raise HTTPException(status_code=400, detail="Meta ads aren't configured")
    return adapter


def _with_lifetime(t: dict, health: dict) -> dict:
    """Meta's lifetime totals when we have them: the daily rows can leave spend out."""
    life = health.get("lifetime")
    if not life:
        return t
    from .stats import derive
    out = derive({**life, "days": t.get("days", 0)})
    out["daily_complete"] = health.get("daily_complete", True)
    return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in out.items()}


def _clean(doc: dict) -> dict:
    return {k: v for k, v in doc.items() if k != "_id"}


@router.get("/overview")
async def overview(db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                   ctx: dict = Depends(get_active_brand_context)) -> dict:
    """Campaign Health for every campaign in the brand, plus what needs attention."""
    brand = _brand(ctx)
    out = []
    from .demo import DEMO_CAMPAIGNS
    records = await db[DEMO_CAMPAIGNS].find({"brand_id": brand}).to_list(10) + \
        await db[engine.CAMPAIGNS].find({"brand_id": brand}).sort("created_at", -1).limit(50).to_list(50)
    for r in records:
        cid = r["campaign_id"]
        rows = await metrics.load(db, cid)
        h = await metrics.health(db, cid)
        goal = await engine.load_goal(db, cid)
        t = _with_lifetime(totals_for_ui(rows), h)
        open_count = await db[engine.DIAGNOSES].count_documents({"campaign_id": cid, "status": "open"})
        out.append({
            "campaign_id": cid, "name": r.get("display_name") or "Campaign",
            "budget_ngn": r.get("budget_ngn"), "ended": bool(r.get("ended_notified")),
            "totals": t, "goal": goal,
            "result_vs_target": (round(t["cost_per_conversation_ngn"] / goal["target_cpl_ngn"], 2)
                                 if goal.get("target_cpl_ngn") and t.get("cost_per_conversation_ngn") else None),
            "budget_used": (round(t["spend_ngn"] / float(r["budget_ngn"]), 3) if r.get("budget_ngn") else None),
            "last_updated": h.get("last_success_at"), "last_error": h.get("last_error") or "",
            "open_issues": open_count,
        })
    policy = await engine.load_policy(db, brand)
    pending = await db[engine.RECOMMENDATIONS].count_documents({"brand_id": brand, "status": "proposed"})
    return {"campaigns": out, "policy": policy, "pending_recommendations": pending,
            "can_change_policy": await _can_change(db, ctx)}


@router.get("/campaigns/{campaign_id}")
async def campaign_detail(campaign_id: str, db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                          ctx: dict = Depends(get_active_brand_context)) -> dict:
    brand = _brand(ctx)
    r = await _campaign(db, brand, campaign_id)
    rows = await metrics.load(db, campaign_id)
    ad_rows = await metrics.load(db, campaign_id, level="ad")
    h = await metrics.health(db, campaign_id)
    ad_ids = sorted({x["ad_id"] for x in ad_rows if x.get("ad_id")} | {r.get("ad_id") or ""} - {""})
    t = _with_lifetime(totals_for_ui(rows), h)
    diagnoses = [_clean(d) for d in await db[engine.DIAGNOSES].find(
        {"campaign_id": campaign_id}).sort("created_at", -1).limit(30).to_list(30)]
    recs = [_clean(x) for x in await db[engine.RECOMMENDATIONS].find(
        {"campaign_id": campaign_id}).sort("created_at", -1).limit(60).to_list(60)]
    variants = await db[creative.VARIANTS].find({"campaign_id": campaign_id}, {"_id": 0}).to_list(50)
    daily: dict[str, dict] = {}
    for x in rows:
        d = daily.setdefault(x["date"], {"date": x["date"], "spend_ngn": 0, "impressions": 0,
                                         "clicks": 0, "conversations": 0})
        for k in ("spend_ngn", "impressions", "clicks", "conversations"):
            d[k] += x.get(k) or 0
    ends = None
    try:
        ends = engine._aware((await _adapter(db, r).fetch_adset_schedule(campaign_id)).get("end_time"))
    except Exception:
        pass
    controls = await _controls(db, r)
    return {
        "campaign_id": campaign_id, "name": r.get("display_name") or "Campaign",
        "totals": t, "daily": [daily[k] for k in sorted(daily)],
        "health": {"last_updated": h.get("last_success_at"), "last_error": h.get("last_error") or "",
                   "landing": h.get("landing") or {}, "source": metrics.SOURCE,
                   "rows_last_pull": h.get("rows_last_pull"), "sample_row": h.get("sample_row") or {},
                   "attribution": metrics.ATTRIBUTION},
        "goal": await engine.load_goal(db, campaign_id),
        "diagnoses": diagnoses, "recommendations": recs,
        "leads": await leads.stats(db, brand, ad_ids, t["spend_ngn"]),
        "follow_ups": await leads.follow_up_gaps(db, brand, ad_ids),
        "creative_test": creative.compare(variants, ad_rows) if variants else None,
        "testing": await _testing(db, r, ad_rows, controls.get("daily_budget_ngn")),
        "forecast": forecast.project(rows, ends),
        "controls": controls,
    }


async def _testing(db, r: dict, ad_rows: list[dict], daily_budget_ngn: Optional[float]) -> dict:
    """The campaign's stage, each creative's verdict, and how the next round should be laid out."""
    goal = await engine.load_goal(db, r["campaign_id"])
    a = await engine.assess(db, r, ad_rows, goal)
    proven = len(a.get("proven_ad_ids") or [])
    daily = float(daily_budget_ngn or r.get("launch_daily_ngn") or 0)
    target = goal.get("target_cost_per_order_ngn") or goal.get("target_cpl_ngn")
    a["next_round"] = stages.recommend_structure(daily, 7, target, proven=proven) if daily else None
    return a


async def _controls(db, r: dict) -> dict:
    """What the owner can change by hand, as Meta holds it right now."""
    adapter = _adapter(db, r)
    from .. import constants as C
    out: dict = {"status": None, "daily_budget_ngn": None, "min_daily_budget_ngn": C.MIN_DAILY_SPEND_NGN,
                 "ads": [], "error": ""}
    try:
        sched = await adapter.fetch_adset_schedule(r["campaign_id"])
        out["status"] = sched.get("effective_status") or sched.get("status")
        out["daily_budget_ngn"] = sched.get("daily_ngn")
        out["ads"] = await act.list_ads(adapter, r)
    except Exception as e:
        out["error"] = str(e)[:200]
    return out


@router.post("/campaigns/{campaign_id}/changes")
async def make_change(campaign_id: str, payload: dict = Body(...),
                      db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                      ctx: dict = Depends(get_active_brand_context)) -> dict:
    """The owner changes the live campaign themselves: pause/resume it or an ad, or set
    the daily budget. Applied on Meta and read back, so Ads Manager shows the same."""
    action = payload.get("action_type")
    if action not in ("pause_ad", "resume_ad", "pause_campaign", "resume_campaign", "set_daily_budget"):
        raise HTTPException(status_code=400, detail="Unknown change.")
    if not await _can_change(db, ctx):
        raise HTTPException(status_code=403, detail="Only an admin can change a campaign.")
    r = await _campaign(db, _brand(ctx), campaign_id)
    params = {k: payload[k] for k in ("ad_id", "to_ngn") if payload.get(k) is not None}
    if action == "set_daily_budget":
        try:
            if float(params.get("to_ngn") or 0) < 1:
                raise ValueError
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Enter a daily budget in naira.")
    if action in ("pause_ad", "resume_ad") and not params.get("ad_id"):
        raise HTTPException(status_code=400, detail="Pick an ad.")
    entry = await engine.manual_change(db, _adapter(db, r), r, action, params, ctx.get("user_id", ""))
    if entry.get("status") == "refused":
        raise HTTPException(status_code=409, detail=entry["reason"])
    return {"action": {k: v for k, v in entry.items() if k != "_id"}}


@router.post("/campaigns/{campaign_id}/refresh")
async def refresh(campaign_id: str, db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                  ctx: dict = Depends(get_active_brand_context)) -> dict:
    r = await _campaign(db, _brand(ctx), campaign_id)
    return await engine.run_campaign(db, _adapter(db, r), r,
                                     notify=lambda rec, d, a=None: engine.notify_owner(db, rec, d, a))


@router.put("/campaigns/{campaign_id}/goal")
async def set_goal(campaign_id: str, payload: dict = Body(...),
                   db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                   ctx: dict = Depends(get_active_brand_context)) -> dict:
    """Targets the campaign is judged against (§4.1). Without one, benchmarks are the
    campaign's own baseline and marked provisional."""
    r = await _campaign(db, _brand(ctx), campaign_id)

    def num(k):
        try:
            v = float(payload.get(k))
            return v if v > 0 else None
        except (TypeError, ValueError):
            return None
    goal = {"campaign_id": campaign_id, "brand_id": r.get("brand_id"),
            "target_cpl_ngn": num("target_cpl_ngn"),
            "target_cost_per_qualified_ngn": num("target_cost_per_qualified_ngn"),
            "target_results": num("target_results"),
            "target_cost_per_order_ngn": num("target_cost_per_order_ngn"),
            "conversion_definition": str(payload.get("conversion_definition") or
                                         "A conversation started from the ad")[:200],
            "updated_by": ctx.get("user_id", ""), "updated_at": datetime.now(timezone.utc)}
    await db[engine.GOALS].update_one({"campaign_id": campaign_id}, {"$set": goal}, upsert=True)
    await engine.event(db, r.get("brand_id"), campaign_id, "goal_updated", actor=ctx.get("user_id", ""))
    # Judged against the new target straight away: a suggestion made against the old
    # one shouldn't sit there until the next hourly check.
    try:
        await engine.run_campaign(db, _adapter(db, r), r)
    except Exception as e:
        print(f"[growth] re-check after goal change failed for {campaign_id}: {e}", flush=True)
    return {"goal": goal}


@router.post("/recommendations/{rec_id}/approve")
async def approve(rec_id: str, payload: Optional[dict] = Body(None),
                  db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                  ctx: dict = Depends(get_active_brand_context)) -> dict:
    """Approve a suggestion as proposed, or with the owner's own figure: a budget
    suggestion can be approved at a different amount (the original stays on record)."""
    brand = _brand(ctx)
    rec = await db[engine.RECOMMENDATIONS].find_one({"id": rec_id, "brand_id": brand})
    if not rec:
        raise HTTPException(status_code=404, detail="Recommendation not found")
    if rec["status"] not in ("proposed", "failed", "deferred"):
        raise HTTPException(status_code=409, detail=f"Already {rec['status']}")
    if not await _can_change(db, ctx):
        raise HTTPException(status_code=403, detail="Only an admin can approve changes to a campaign.")
    edited = (payload or {}).get("to_ngn")
    if edited is not None:
        if rec["action_type"] != "set_daily_budget":
            raise HTTPException(status_code=400, detail="Only a budget suggestion can be approved at a different amount.")
        try:
            to = float(edited)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Enter a daily budget in naira.")
        rec["original_parameters"] = dict(rec.get("parameters") or {})
        rec["parameters"] = {**(rec.get("parameters") or {}), "to_ngn": to}
        rec["summary"] = f"Set the daily budget to ₦{to:,.0f} (edited from the suggestion)"
        await db[engine.RECOMMENDATIONS].update_one({"id": rec_id}, {"$set": {
            "parameters": rec["parameters"], "original_parameters": rec["original_parameters"],
            "summary": rec["summary"], "edited_by": ctx.get("user_id", "")}})
        await engine.event(db, brand, rec["campaign_id"], "recommendation_edited", recommendation_id=rec_id,
                           actor=ctx.get("user_id", ""), before=rec["original_parameters"], after=rec["parameters"])
    record = await _campaign(db, brand, rec["campaign_id"])
    result = await engine.approve(db, _adapter(db, record), record, _clean(rec), ctx.get("user_id", ""))
    if result.get("status") == "refused":
        raise HTTPException(status_code=409, detail=result["reason"])
    return {"action": result}


@router.post("/recommendations/{rec_id}/decide")
async def decide(rec_id: str, payload: dict = Body(...),
                 db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                 ctx: dict = Depends(get_active_brand_context)) -> dict:
    """Reject a suggestion, defer it for a few days, or mark one you carried out yourself as done."""
    brand = _brand(ctx)
    rec = await db[engine.RECOMMENDATIONS].find_one({"id": rec_id, "brand_id": brand})
    if not rec:
        raise HTTPException(status_code=404, detail="Recommendation not found")
    decision = payload.get("decision")
    if decision not in ("rejected", "done", "deferred"):
        raise HTTPException(status_code=400, detail="decision must be rejected, done or deferred")
    now = datetime.now(timezone.utc)
    update = {"status": decision, "decided_by": ctx.get("user_id", ""), "decided_at": now,
              "note": str(payload.get("note") or "")[:300]}
    if decision == "deferred":
        # Comes back as a live suggestion after the wait if the problem is still there.
        days = max(1, min(int(payload.get("days") or 3), 30))
        update["deferred_until"] = now + timedelta(days=days)
    if decision == "done":
        # A change made outside URI is still measured: log it so its window is evaluated.
        entry = {"action_id": rec_id, "idempotency_key": rec_id, "brand_id": brand,
                 "campaign_id": rec["campaign_id"], "recommendation_id": rec_id,
                 "action_type": rec["action_type"], "parameters": rec.get("parameters") or {},
                 "actor": ctx.get("user_id", ""), "mode": "manual", "status": "executed",
                 "requested_change": rec.get("summary"), "verified": False,
                 "executed_at": now,
                 "evaluate_after": now + timedelta(days=int(rec.get("eval_window_days") or 3))}
        await db[act.ACTIONS].update_one({"idempotency_key": rec_id}, {"$set": entry}, upsert=True)
    await db[engine.RECOMMENDATIONS].update_one({"id": rec_id}, {"$set": update})
    await engine.event(db, brand, rec["campaign_id"], f"recommendation_{decision}",
                       recommendation_id=rec_id, actor=ctx.get("user_id", ""))
    return {"status": decision}


@router.post("/actions/{action_id}/undo")
async def undo(action_id: str, db: AsyncIOMotorDatabase = Depends(get_db_dependency),
               ctx: dict = Depends(get_active_brand_context)) -> dict:
    """Reverse an executed change, as a new audited action."""
    brand = _brand(ctx)
    a = await db[act.ACTIONS].find_one({"action_id": action_id, "brand_id": brand})
    if not a or a.get("status") not in ("executed", "unverified") or a.get("mode") == "manual":
        raise HTTPException(status_code=404, detail="Nothing to undo")
    if not await _can_change(db, ctx):
        raise HTTPException(status_code=403, detail="Only an admin can change a campaign.")
    record = await _campaign(db, brand, a["campaign_id"])
    before = a.get("before_state") or {}
    ad = {"ad_id": (a.get("parameters") or {}).get("ad_id")}
    reverse = {"pause_ad": ("resume_ad", ad), "resume_ad": ("pause_ad", ad),
               "pause_campaign": ("resume_campaign", {}),
               "resume_campaign": ("pause_campaign", {}),
               "set_daily_budget": ("set_daily_budget", {
                   "from_ngn": (a.get("parameters") or {}).get("to_ngn"),
                   "to_ngn": before.get("daily_budget_ngn")})}.get(a["action_type"])
    if not reverse or (reverse[0] == "set_daily_budget" and not reverse[1]["to_ngn"]):
        raise HTTPException(status_code=400, detail="This change can't be undone automatically.")
    rec = {"id": f"undo:{action_id}", "action_type": reverse[0], "parameters": reverse[1],
           "summary": f"Undo: {a.get('requested_change')}", "brand_id": brand,
           "campaign_id": a["campaign_id"], "eval_window_days": 1, "executable": True}
    entry = await act.execute(db, _adapter(db, record), record, rec, actor=ctx.get("user_id", ""), mode="undo")
    await engine.event(db, brand, a["campaign_id"], "action_undone", action_id=action_id,
                       status=entry["status"], actor=ctx.get("user_id", ""))
    return {"action": entry}


@router.get("/history")
async def history(campaign_id: Optional[str] = None,
                  db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                  ctx: dict = Depends(get_active_brand_context)) -> dict:
    """Optimization History (§8): every change with trigger, before/after, actor,
    Meta's answer and the measured outcome; plus the event trail."""
    q = {"brand_id": _brand(ctx)}
    if campaign_id:
        q["campaign_id"] = campaign_id
    actions = [_clean(a) for a in await db[act.ACTIONS].find(q).sort("executed_at", -1).limit(100).to_list(100)]
    events = [_clean(e) for e in await db[engine.EVENTS].find(q).sort("at", -1).limit(200).to_list(200)]
    return {"actions": actions, "events": events,
            "track_record": await evaluate.track_record(db, _brand(ctx))}


@router.get("/policy")
async def get_policy(db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                     ctx: dict = Depends(get_active_brand_context)) -> dict:
    return {"policy": await engine.load_policy(db, _brand(ctx)),
            "can_change": await _can_change(db, ctx),
            "autonomous_actions": list(pol.AUTONOMOUS_ACTIONS)}


@router.put("/policy")
async def put_policy(payload: dict = Body(...), db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                     ctx: dict = Depends(get_active_brand_context)) -> dict:
    brand = _brand(ctx)
    if not await _can_change(db, ctx):
        raise HTTPException(status_code=403, detail="Only an admin can change automation settings.")
    current = await engine.load_policy(db, brand)
    raw = {**current, **payload}
    # Turning autonomy on is recorded consent: who, when. Anything else keeps it.
    if payload.get("mode") == "autonomous" and current["mode"] != "autonomous":
        if not payload.get("confirm_autonomous"):
            raise HTTPException(status_code=400, detail="Confirm you authorise URI to make these changes on its own.")
        raw["autonomous_authorized_by"] = ctx.get("user_id", "")
        raw["autonomous_authorized_at"] = datetime.now(timezone.utc)
    if payload.get("mode") in ("advisory", "approval"):
        raw["autonomous_authorized_by"], raw["autonomous_authorized_at"] = "", None
    clean = pol.normalize(raw)
    await db[engine.POLICIES].update_one({"brand_id": brand}, {"$set": {**clean, "brand_id": brand,
                                         "updated_by": ctx.get("user_id", ""),
                                         "updated_at": datetime.now(timezone.utc)}}, upsert=True)
    await engine.event(db, brand, "", "policy_updated", actor=ctx.get("user_id", ""), mode=clean["mode"],
                       emergency_stop=clean["emergency_stop"])
    return {"policy": clean}


@router.post("/emergency-stop")
async def emergency_stop(payload: dict = Body(default={}),
                         db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                         ctx: dict = Depends(get_active_brand_context)) -> dict:
    brand = _brand(ctx)
    on = bool(payload.get("on", True))
    await db[engine.POLICIES].update_one({"brand_id": brand}, {"$set": {
        "brand_id": brand, "emergency_stop": on, "updated_by": ctx.get("user_id", ""),
        "updated_at": datetime.now(timezone.utc)}}, upsert=True)
    await engine.event(db, brand, "", "emergency_stop", on=on, actor=ctx.get("user_id", ""))
    return {"policy": await engine.load_policy(db, brand)}


@router.post("/campaigns/{campaign_id}/variation-jobs")
async def start_variation_job(campaign_id: str, payload: dict = Body(...),
                              db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                              ctx: dict = Depends(get_active_brand_context)) -> dict:
    """Make a variation in the background: see ad_jobs.py for why."""
    from .. import ad_jobs
    await _campaign(db, _brand(ctx), campaign_id)
    return {"job_id": await ad_jobs.start(db, _brand(ctx), lambda: make_variation(campaign_id, payload, db, ctx))}


@router.post("/campaigns/{campaign_id}/variations")
async def make_variation(campaign_id: str, payload: dict = Body(...),
                         db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                         ctx: dict = Depends(get_active_brand_context)) -> dict:
    """One new ad based on a winner, added to the ad set the winner runs in. One per
    request, because a single ad takes most of the connection's 120 seconds."""
    from app.services.CreditService import credit_service
    from ..creative import generate_ad_creative
    from ..policy import Severity, review_ad_creative
    from . import variations

    r = await _campaign(db, _brand(ctx), campaign_id)
    if (r.get("platform") or "meta") != "meta":
        raise HTTPException(status_code=400, detail="Variations are only available on Instagram & Facebook.")
    source_ad = str(payload.get("ad_id") or "")
    ad_ids = list(r.get("ad_ids") or ([r["ad_id"]] if r.get("ad_id") else []))
    if source_ad not in ad_ids:
        raise HTTPException(status_code=404, detail="That ad isn't in this campaign.")
    if len(ad_ids) >= variations.MAX_ADS:
        raise HTTPException(status_code=400, detail=f"This campaign already has {variations.MAX_ADS} ads. Pause one first.")
    user_id = ctx.get("user_id") or ""
    if not await credit_service.check_sufficient_credits(user_id, required=1):
        raise HTTPException(status_code=402, detail="You're out of content credits. Top up to make a variation.")
    adapter = _adapter(db, r)
    if getattr(adapter, "demo", False):
        raise HTTPException(status_code=400, detail="Variations aren't available on the demo campaign.")
    try:
        source = await variations.read_source(adapter, source_ad)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=_plain(e))
    ad = await generate_ad_creative(
        r.get("display_name") or r.get("name") or "Your Business", r.get("category") or "",
        r.get("goal") or "messages",
        (f"Make a fresh variation of this winning ad. Keep its core message, change the hook and "
         f"the picture.\nIts headline: {source['headline']}\nIts text: {source['text']}"),
        user_id=user_id, db=db, brand_id=_brand(ctx), city=r.get("city") or "",
        destination_type=r.get("destination_type") or "whatsapp",
        destination_cta=r.get("destination_cta") or "")
    if not ad.image_url:
        raise HTTPException(status_code=503, detail=await unavailable_message(
            db, "We couldn't make that ad just now. Please try again.", not_charged=True))
    if any(v.severity == Severity.BLOCK for v in review_ad_creative(ad.headline, ad.primary_text).violations):
        raise HTTPException(status_code=400, detail="That version didn't pass the ad policy check. Please try again.")
    try:
        new_ad = await variations.add_to_ad_set(
            adapter, source, ad.headline, ad.primary_text, ad.image_url,
            f"JaneAds-{r.get('business_id')}-ad-variation-{len(ad_ids) + 1}")
    except (RuntimeError, ValueError) as e:
        raise HTTPException(status_code=502, detail=_plain(e))
    await credit_service.deduct_credit(user_id, campaign_id=campaign_id, reason="campaign_generation")
    await db["jane_ads_meta_campaigns"].update_one(
        {"campaign_id": campaign_id}, {"$set": {"ad_ids": [*ad_ids, new_ad]}})
    await creative.register(db, _brand(ctx), campaign_id, new_ad,
                            {"concept": f"Variation of {source['headline']}"[:200], "hook": ad.headline,
                             "image": ad.image_url}, "variations", user_id)
    await engine.event(db, _brand(ctx), campaign_id, "variation_added", actor=user_id, source_ad=source_ad, ad_id=new_ad)
    return {"ad_id": new_ad, "headline": ad.headline, "primary_text": ad.primary_text, "image_url": ad.image_url}


@router.post("/campaigns/{campaign_id}/variants")
async def add_variant(campaign_id: str, payload: dict = Body(...),
                      db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                      ctx: dict = Depends(get_active_brand_context)) -> dict:
    r = await _campaign(db, _brand(ctx), campaign_id)
    if not payload.get("ad_id"):
        raise HTTPException(status_code=400, detail="ad_id is required")
    v = await creative.register(db, r.get("brand_id"), campaign_id, str(payload["ad_id"]),
                                payload.get("attributes") or {}, str(payload.get("test_group") or ""),
                                ctx.get("user_id", ""))
    return {"variant": {k: v[k] for k in v if k != "_id"}}


@router.get("/structure")
async def structure(daily_budget_ngn: float, days: int = 7, target_cost_ngn: Optional[float] = None,
                    concepts: Optional[int] = None,
                    _ctx: dict = Depends(get_active_brand_context)) -> dict:
    """How many concepts a budget can genuinely test, and how to lay them out on Meta."""
    if daily_budget_ngn <= 0 or days < 1:
        raise HTTPException(status_code=400, detail="Enter a daily budget and a number of days.")
    return stages.recommend_structure(daily_budget_ngn, days,
                                      target_cost_ngn if target_cost_ngn and target_cost_ngn > 0 else None,
                                      concepts)


@router.get("/experiments")
async def experiments(status: Optional[str] = None, limit: int = 100,
                      db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                      ctx: dict = Depends(get_active_brand_context)) -> dict:
    """What each creative this brand has run taught us, newest first."""
    q: dict = {"brand_id": _brand(ctx)}
    if status:
        q["status"] = status
    docs = await db[engine.EXPERIMENTS].find(q, {"_id": 0}).sort("updated_at", -1) \
        .limit(max(1, min(limit, 500))).to_list(500)
    return {"experiments": docs}


@router.patch("/leads/{conversation_id}")
async def set_lead_stage(conversation_id: str, payload: dict = Body(...),
                         db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                         ctx: dict = Depends(get_active_brand_context)) -> dict:
    """A person records what happened to a lead (§4.6). The provenance is kept."""
    from bson import ObjectId
    from app.agents.inbox.entities import CONVERSATIONS
    stage = payload.get("stage")
    if stage not in leads.STAGES:
        raise HTTPException(status_code=400, detail=f"stage must be one of {', '.join(leads.STAGES)}")
    if not ObjectId.is_valid(conversation_id):
        raise HTTPException(status_code=404, detail="Not found")
    update = {"lead_stage": stage, "lead_stage_by": ctx.get("user_id", ""),
              "lead_stage_at": datetime.now(timezone.utc), "lead_stage_source": "user"}
    try:
        if payload.get("value") is not None:
            update["lead_value"] = max(0.0, float(payload["value"]))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="value must be a number")
    res = await db[CONVERSATIONS].update_one(
        {"_id": ObjectId(conversation_id), "workspace_id": _brand(ctx)}, {"$set": update})
    if not res.matched_count:
        raise HTTPException(status_code=404, detail="Not found")
    await engine.event(db, _brand(ctx), "", "business_outcome_manually_recorded", actor=ctx.get("user_id", ""),
                       conversation_id=conversation_id, stage=stage, value_ngn=update.get("lead_value"))
    return {"status": "ok", "stage": stage}


@router.get("/admin/insights-probe/{campaign_id}")
async def insights_probe(campaign_id: str, level: str = "campaign", time_increment: str = "1",
                         date_preset: str = "", since: str = "", until: str = "",
                         fields: str = "date_start,spend,impressions,clicks,actions",
                         db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                         token: dict = Depends(_jwt())) -> dict:
    """Ads admins only: one raw, read-only insights query, to see exactly what Meta
    returns for given parameters. Never writes anything."""
    import httpx
    from ..router import _require_ads_admin
    _require_ads_admin(token)
    adapter = _adapter(db)
    params = {"access_token": adapter._access_token, "level": level, "fields": fields, "limit": 100}
    if time_increment:
        params["time_increment"] = time_increment
    if date_preset:
        params["date_preset"] = date_preset
    if since and until:
        import json as _json
        params["time_range"] = _json.dumps({"since": since, "until": until})
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(f"{adapter._graph_base}/{campaign_id}/insights", params=params)
    body = resp.json()
    for row in body.get("data") or []:
        row["actions"] = {a.get("action_type"): a.get("value") for a in row.get("actions") or []
                          if "conversation" in (a.get("action_type") or "")}
    body.pop("paging", None)
    return body


@router.get("/admin/graph-probe")
async def graph_probe(path: str, fields: str = "", db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                      token: dict = Depends(_jwt())) -> dict:
    """Ads admins only: a read-only GET of one Graph API node with URI's ads token, to
    diagnose what Meta holds for a Page, ad set or ad. Never writes."""
    import re as _re
    import httpx
    from ..router import _require_ads_admin
    _require_ads_admin(token)
    if not _re.fullmatch(r"[A-Za-z0-9_/]{1,120}", path) or "token" in path.lower():
        raise HTTPException(status_code=400, detail="path must be a plain node id or edge")
    adapter = _adapter(db)
    params = {"access_token": adapter._access_token}
    if fields:
        params["fields"] = fields
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(f"{adapter._graph_base}/{path.strip('/')}", params=params)
    body = resp.json()
    body.pop("paging", None)
    return body


@router.post("/admin/demo")
async def seed_demo(db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                    ctx: dict = Depends(get_active_brand_context),
                    token: dict = Depends(_jwt())) -> dict:
    """Ads admins only: replace the active brand's demo campaigns with fresh ones."""
    from ..router import _require_ads_admin
    from . import demo
    _require_ads_admin(token)
    return {"campaigns": await demo.seed(db, _brand(ctx), ctx.get("user_id", ""))}


@router.delete("/admin/demo")
async def clear_demo(db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                     ctx: dict = Depends(get_active_brand_context),
                     token: dict = Depends(_jwt())) -> dict:
    from ..router import _require_ads_admin
    from . import demo
    _require_ads_admin(token)
    return {"removed": await demo.clear(db, _brand(ctx))}
