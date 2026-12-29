"""
Admin-only endpoints for user management
Only accessible by admin email: urisocialingsight@gmail.com
"""
from fastapi import APIRouter, Depends, HTTPException, Query
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel, Field
from typing import List, Optional
from datetime import datetime, timedelta
import asyncio
import secrets
import string
import secrets
import string
from app.core.auth_bearer import JWTBearer
from app.core.config import settings
from app.database import get_db
from app.services.CreditService import credit_service
from app.services.TrialService import trial_service
from app.services.EmailService import email_service
from app.domain.models.billing_models import (
    AccessCode,
    CreateAccessCodeRequest,
    UpdateAccessCodeRequest,
)
from app.domain.models.billing_models import (
    AccessCode,
    CreateAccessCodeRequest,
    UpdateAccessCodeRequest,
)

router = APIRouter(
    prefix="/api/admin",
    tags=["Admin"],
)

def _billing_user_id(user: dict) -> str:
    """
    The id that keys user_credits/user_trials/workspaces/content_drafts/
    brand_profiles across this codebase is users.userId (a UUID set at signup —
    see auth_router.py's three insert_one calls, all of which set it, plus
    get_user_id() in billing_router.py which pulls this same field straight
    out of the JWT). It is NOT str(users._id) — the Mongo ObjectId. Every read
    below used str(_id) instead, which meant every credit/trial number this
    router ever showed an admin was looking up a different, almost-certainly-
    empty record. _id remains the right identifier for the /users/{id} route
    param itself (that lookup is genuinely by _id); this is only for querying
    the collections that key off userId.
    """
    return user.get("userId") or str(user.get("_id"))


async def _billing_summary(billing_id: str) -> tuple[int, str]:
    """
    Returns (credits_balance, subscription_tier_label) using the SAME
    canonical CreditService.get_credit_balance/TrialService.get_trial_status
    this backend uses everywhere else (the user's own dashboard, the billing
    endpoints). This router used to hand-roll its own copy of this logic —
    reading user_credits/user_trials directly and adding trial_credits
    whenever they were nonzero, with no check on whether the trial had
    actually expired by date. That drifted out of sync with the real
    balance calculation (which does check trial_end_date), so this admin
    panel could show a different number than the user's own account ever
    would. Delegating here instead of maintaining a second copy.
    """
    balance = await credit_service.get_credit_balance(billing_id)
    tier = balance.subscription_tier or "free"
    if tier == "free" and balance.trial_credits_included > 0:
        tier = "trial"
    return balance.credits_remaining, tier


def _bootstrap_admin_emails() -> set:
    return {e.strip().lower() for e in (settings.ADMIN_EMAILS or "").split(",") if e.strip()}


async def _is_admin_email(email: str, db: AsyncIOMotorDatabase) -> bool:
    """
    Admin status has two sources: the env-configured ADMIN_EMAILS allowlist
    (the bootstrap admin(s) — always valid, survives any DB state) and the
    per-user `is_admin` flag on the users collection (grantable/revocable
    from the admin UI, see /users/{id}/admin/grant|revoke below). Either
    grants access.
    """
    if email.lower() in _bootstrap_admin_emails():
        return True
    user = await db["users"].find_one({"email": email}, {"is_admin": 1})
    return bool(user and user.get("is_admin"))


async def _is_support_email(email: str, db: AsyncIOMotorDatabase) -> bool:
    """
    Support access (jane-whatsapp-reply escalation replies) — same DB-driven
    boolean-flag pattern as _is_admin_email, not a generalized roles list (only
    two roles exist so far, doesn't justify the extra pattern). Admins always
    have support access implicitly — no separate grant needed for the bootstrap
    admin, and any admin can already do everything a support agent can.
    """
    if await _is_admin_email(email, db):
        return True
    user = await db["users"].find_one({"email": email}, {"is_support": 1})
    return bool(user and user.get("is_support"))


async def verify_support(
    jwt_payload: dict = Depends(JWTBearer()),
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> dict:
    """Verify the user has support access (admin or is_support) — used by
    jane_escalations_router.py."""
    if not jwt_payload:
        raise HTTPException(status_code=401, detail="Invalid authentication token")

    claims = jwt_payload.get("claims", {})
    user_email = claims.get("email")
    if not user_email:
        raise HTTPException(status_code=401, detail="Invalid token: email not found")

    if not await _is_support_email(user_email, db):
        raise HTTPException(status_code=403, detail="Access denied. Support access required.")

    return jwt_payload


async def verify_admin(
    jwt_payload: dict = Depends(JWTBearer()),
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> dict:
    """Verify that the user is an admin"""
    if not jwt_payload:
        raise HTTPException(status_code=401, detail="Invalid authentication token")

    # Extract email from JWT claims
    claims = jwt_payload.get("claims", {})
    user_email = claims.get("email")

    if not user_email:
        raise HTTPException(status_code=401, detail="Invalid token: email not found")

    if not await _is_admin_email(user_email, db):
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")

    return jwt_payload


@router.get("/me")
async def get_my_admin_status(
    jwt_payload: dict = Depends(JWTBearer()),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Tells any authenticated user whether THEY are an admin — unlike every
    other endpoint in this router, deliberately not gated by verify_admin,
    since its entire purpose is answering that question for the frontend's
    nav-visibility check.
    """
    claims = jwt_payload.get("claims", {})
    user_email = claims.get("email")
    if not user_email:
        raise HTTPException(status_code=401, detail="Invalid token: email not found")
    is_admin = await _is_admin_email(user_email, db)
    # Admins always have support access implicitly — avoid a second DB read when
    # we already know the answer.
    is_support = is_admin or await _is_support_email(user_email, db)
    return {"is_admin": is_admin, "is_support": is_support}


@router.get("/users")
async def get_all_users(
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    search: Optional[str] = None,
    sort_by: str = Query("createdAt", enum=["createdAt", "email", "name"]),
    sort_order: str = Query("desc", enum=["asc", "desc"]),
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db)
):
    """
    Get all users with pagination, search, and sorting
    Admin only endpoint
    """
    # Build query
    query = {}
    if search:
        query["$or"] = [
            {"email": {"$regex": search, "$options": "i"}},
            {"first_name": {"$regex": search, "$options": "i"}},
            {"last_name": {"$regex": search, "$options": "i"}},
        ]

    # Count total users
    total_users = await db["users"].count_documents(query)

    # Calculate pagination
    skip = (page - 1) * limit
    total_pages = (total_users + limit - 1) // limit

    # Sort order
    sort_direction = -1 if sort_order == "desc" else 1

    # Map frontend sort_by to actual DB field names
    sort_field_map = {
        "createdAt": "created_at",
        "email": "email",
        "name": "first_name"  # Sort by first_name when sorting by name
    }
    db_sort_field = sort_field_map.get(sort_by, "created_at")

    # Fetch users
    cursor = db["users"].find(query).sort(db_sort_field, sort_direction).skip(skip).limit(limit)
    users = []

    async for user in cursor:
        user_id = str(user.get("_id"))
        billing_id = _billing_user_id(user)

        credits_balance, subscription_tier = await _billing_summary(billing_id)

        # Build full name from first_name and last_name
        first_name = user.get("first_name", "")
        last_name = user.get("last_name", "")
        full_name = f"{first_name} {last_name}".strip() if first_name or last_name else None

        user_data = {
            "id": user_id,
            "email": user.get("email"),
            "firstName": first_name,
            "lastName": last_name,
            "name": full_name,
            "createdAt": user.get("created_at"),
            "subscription_tier": subscription_tier,
            "trial_start": user.get("trial_start"),
            "trial_end": user.get("trial_end"),
            "credits_balance": credits_balance,
            "phone": user.get("phone"),
            "is_admin": bool(user.get("is_admin")),
        }
        users.append(user_data)

    return {
        "users": users,
        "pagination": {
            "total": total_users,
            "page": page,
            "limit": limit,
            "total_pages": total_pages,
        }
    }


@router.get("/users/recent")
async def get_recent_users(
    days: int = Query(7, ge=1, le=90),
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db)
):
    """
    Get recently signed up users
    Admin only endpoint
    """
    from datetime import timedelta

    cutoff_date = datetime.utcnow() - timedelta(days=days)

    query = {
        "created_at": {"$gte": cutoff_date}
    }

    cursor = db["users"].find(query).sort("created_at", -1)
    users = []

    async for user in cursor:
        user_id = str(user.get("_id"))
        billing_id = _billing_user_id(user)

        credits_balance, subscription_tier = await _billing_summary(billing_id)

        # Build full name
        first_name = user.get("first_name", "")
        last_name = user.get("last_name", "")
        full_name = f"{first_name} {last_name}".strip() if first_name or last_name else None

        user_data = {
            "id": user_id,
            "email": user.get("email"),
            "firstName": first_name,
            "lastName": last_name,
            "name": full_name,
            "createdAt": user.get("created_at"),
            "subscription_tier": subscription_tier,
            "trial_end": user.get("trial_end"),
            "credits_balance": credits_balance,
            "is_admin": bool(user.get("is_admin")),
        }
        users.append(user_data)

    return {
        "users": users,
        "count": len(users),
        "days": days
    }


@router.get("/users/{user_id}")
async def get_user_details(
    user_id: str,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db)
):
    """
    Get detailed information about a specific user
    Admin only endpoint
    """
    from bson import ObjectId

    user = await db["users"].find_one({"_id": ObjectId(user_id)})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    billing_id = _billing_user_id(user)

    credits_balance, subscription_tier = await _billing_summary(billing_id)

    # Build full name
    first_name = user.get("first_name", "")
    last_name = user.get("last_name", "")
    full_name = f"{first_name} {last_name}".strip() if first_name or last_name else None

    # Get user's brand profiles
    brand_profiles = []
    async for profile in db["brand_profiles"].find({"user_id": billing_id}):
        brand_profiles.append({
            "id": str(profile.get("_id")),
            "brand_name": profile.get("brand_name"),
            "industry": profile.get("industry"),
            "created_at": profile.get("created_at"),
        })

    # Get user's content count — content_drafts is the real collection name
    # (generated_content doesn't exist; see carousel_generation_service.py /
    # approval_workflow_service.py / video_edit_service.py, all of which write
    # to content_drafts keyed by this same billing_id).
    content_count = await db["content_drafts"].count_documents({"user_id": billing_id})

    # Get user's workspaces — WorkspaceService.py writes these with a
    # "user_id" field, not "owner_id".
    workspaces = []
    async for workspace in db["workspaces"].find({"user_id": billing_id}):
        workspaces.append({
            "id": str(workspace.get("_id")),
            "name": workspace.get("name"),
            "created_at": workspace.get("created_at"),
        })

    user_data = {
        "id": user_id,
        "email": user.get("email"),
        "firstName": first_name,
        "lastName": last_name,
        "name": full_name,
        "phone": user.get("phone"),
        "createdAt": user.get("created_at"),
        "subscription_tier": subscription_tier,
        "trial_start": user.get("trial_start"),
        "trial_end": user.get("trial_end"),
        "credits_balance": credits_balance,
        "brand_profiles": brand_profiles,
        "ad_wallets": await _ad_wallets(db, billing_id),
        "content_count": content_count,
        "workspaces": workspaces,
        "is_admin": bool(user.get("is_admin")),
    }

    return user_data


@router.post("/users/{user_id}/admin/grant")
async def grant_admin(
    user_id: str,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Grant admin access to a user. Admin-only — an existing admin must do the granting."""
    from bson import ObjectId

    result = await db["users"].update_one({"_id": ObjectId(user_id)}, {"$set": {"is_admin": True}})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="User not found")
    return {"user_id": user_id, "is_admin": True}


@router.post("/users/{user_id}/admin/revoke")
async def revoke_admin(
    user_id: str,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Revoke a user's admin access. Blocks revoking your own access — a
    DB-granted admin could otherwise lock themselves out with no one else
    able to undo it (the bootstrap ADMIN_EMAILS allowlist is the only account
    guaranteed to always regain access, and self-revoke isn't worth risking
    that gap for).
    """
    from bson import ObjectId

    target = await db["users"].find_one({"_id": ObjectId(user_id)}, {"email": 1})
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    acting_email = (admin_user.get("claims", {}) or {}).get("email", "")
    if target.get("email", "").lower() == acting_email.lower():
        raise HTTPException(status_code=400, detail="Cannot revoke your own admin access — ask another admin.")

    await db["users"].update_one({"_id": ObjectId(user_id)}, {"$set": {"is_admin": False}})
    return {"user_id": user_id, "is_admin": False}


@router.post("/users/{user_id}/support/grant")
async def grant_support(
    user_id: str,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Grant support access (jane-whatsapp-reply escalation replies) to a user.
    Admin-only — mirrors grant_admin exactly."""
    from bson import ObjectId

    result = await db["users"].update_one({"_id": ObjectId(user_id)}, {"$set": {"is_support": True}})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="User not found")
    return {"user_id": user_id, "is_support": True}


@router.post("/users/{user_id}/support/revoke")
async def revoke_support(
    user_id: str,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Revoke support access. No self-revoke guard here unlike revoke_admin —
    losing support access isn't a lockout risk, any admin (who always has
    implicit support access) can re-grant it."""
    from bson import ObjectId

    result = await db["users"].update_one({"_id": ObjectId(user_id)}, {"$set": {"is_support": False}})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="User not found")
    return {"user_id": user_id, "is_support": False}


class CreditAdjustRequest(BaseModel):
    amount: int = Field(..., description="Signed delta — positive grants, negative claws back")
    reason: Optional[str] = Field(default=None, description="Admin's free-text note for this adjustment")


async def _resolve_billing_id(user_id: str, db: AsyncIOMotorDatabase) -> str:
    """
    The credits/trial/adjust endpoints take the users._id (what the frontend
    has as user.id from the list/detail views), but user_credits/user_trials
    are keyed by users.userId — see _billing_user_id's docstring above. Resolve
    it here so a credit or trial adjustment actually lands on the record the
    user's own session reads, instead of silently writing a phantom record
    under the wrong id.
    """
    from bson import ObjectId

    user = await db["users"].find_one({"_id": ObjectId(user_id)})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return _billing_user_id(user)


async def _ad_wallets(db: AsyncIOMotorDatabase, billing_id: str) -> list[dict]:
    """The user's brand accounts and each one's ad wallet. Wallets are keyed by the
    brand ACCOUNT id (brnd_…, what the app switches between), not the brand_profiles
    _id — reading that showed ₦0 for a brand holding money."""
    from app.agents.jane_ads.store import MongoWalletStore
    from app.agents.jane_ads.wallet import WalletService
    from app.services.BrandAccountService import BrandAccountService

    wallet = WalletService(MongoWalletStore(db))
    brands = await BrandAccountService.list_brands_for_user(billing_id, db)
    return [{"brand_id": b.brand_id, "name": b.name, "ad_wallet_ngn": await wallet.get_balance(b.brand_id)}
            for b in brands]


class AdWalletCreditRequest(BaseModel):
    amount_ngn: float = Field(..., gt=0)
    reason: Optional[str] = None


async def _admin_wallet_change(user_id: str, brand_id: str, admin_user: dict, db: AsyncIOMotorDatabase):
    from app.agents.jane_ads.store import MongoWalletStore
    from app.agents.jane_ads.wallet import WalletService
    from app.services.AgencyService import AgencyService

    billing_id = await _resolve_billing_id(user_id, db)
    if brand_id not in await AgencyService.accessible_brand_ids(billing_id, db):
        raise HTTPException(status_code=404, detail="That brand doesn't belong to this user")
    actor = (admin_user.get("email") or (admin_user.get("claims") or {}).get("email") or "admin").lower()
    return WalletService(MongoWalletStore(db)), actor


@router.post("/users/{user_id}/brands/{brand_id}/ad-wallet/credit")
async def credit_brand_ad_wallet(
    user_id: str,
    brand_id: str,
    body: AdWalletCreditRequest,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Add money to one of a user's brand ad wallets without a payment — goes through
    WalletService.top_up so balance and ledger move together, with the admin on the
    reference so it is never mistaken for a real payment."""
    import uuid

    wallet, actor = await _admin_wallet_change(user_id, brand_id, admin_user, db)
    await wallet.top_up(brand_id, body.amount_ngn, reference=f"manual:{actor}:{uuid.uuid4().hex[:12]}",
                        enforce_minimum=False)
    print(f"[admin] {actor} added NGN{body.amount_ngn:,.0f} to ad wallet {brand_id} "
          f"— {body.reason or 'no reason'}", flush=True)
    return {"brand_id": brand_id, "ad_wallet_ngn": await wallet.get_balance(brand_id)}


@router.post("/users/{user_id}/brands/{brand_id}/ad-wallet/debit")
async def debit_brand_ad_wallet(
    user_id: str,
    brand_id: str,
    body: AdWalletCreditRequest,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Take money out of a brand's ad wallet (a correction). Refused if the wallet holds
    less than the amount; recorded in the ledger as an adjustment with the admin on it."""
    import uuid
    from app.agents.jane_ads.wallet import InsufficientFundsError

    wallet, actor = await _admin_wallet_change(user_id, brand_id, admin_user, db)
    try:
        await wallet.remove_funds(brand_id, body.amount_ngn, reference=f"manual:{actor}:{uuid.uuid4().hex[:12]}")
    except InsufficientFundsError as e:
        raise HTTPException(status_code=400, detail=str(e))
    print(f"[admin] {actor} removed NGN{body.amount_ngn:,.0f} from ad wallet {brand_id} "
          f"— {body.reason or 'no reason'}", flush=True)
    return {"brand_id": brand_id, "ad_wallet_ngn": await wallet.get_balance(brand_id)}


@router.post("/users/{user_id}/credits/adjust")
async def adjust_user_credits(
    user_id: str,
    body: CreditAdjustRequest,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Adjust a user's bonus credit balance by a signed amount, floored at 0.
    Replaces raw MongoDB edits with an auditable, logged operation.
    """
    billing_id = await _resolve_billing_id(user_id, db)
    wallet = await credit_service.admin_adjust_credits(billing_id, body.amount, notes=body.reason)
    return {
        "user_id": user_id,
        "credits_balance": wallet.credits_remaining,
        "bonus_credits": wallet.bonus_credits,
        "total_credits": wallet.total_credits,
    }


class SetSubscriptionRequest(BaseModel):
    plan_tier_id: str = Field(..., description="subscription_tiers.tier_id to grant, e.g. 'starter'")
    duration_days: int = Field(default=30, gt=0, description="How many days this grant lasts before falling back to free")
    reason: Optional[str] = Field(default=None, description="Admin's free-text note for this grant")


@router.post("/users/{user_id}/subscription/set")
async def set_user_subscription(
    user_id: str,
    body: SetSubscriptionRequest,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Directly assign a user a subscription tier. This is the actual "change
    this user's plan" action — /credits/adjust above only ever touches
    bonus_credits, which is why topping a user up to 20 credits there never
    made the admin panel stop showing "free"; a bonus grant and a plan
    change are different things.
    """
    billing_id = await _resolve_billing_id(user_id, db)

    tier = await db["subscription_tiers"].find_one({"tier_id": body.plan_tier_id})
    if not tier:
        raise HTTPException(status_code=404, detail=f"Plan '{body.plan_tier_id}' not found")

    wallet = await credit_service.admin_set_subscription(
        billing_id,
        body.plan_tier_id,
        tier.get("credits_monthly", tier.get("credits", 0)),
        body.duration_days,
        notes=body.reason,
    )
    return {
        "user_id": user_id,
        "subscription_tier": wallet.subscription_tier,
        "end_date": wallet.end_date.isoformat() if wallet.end_date else None,
        "credits_balance": wallet.credits_remaining,
    }


class ClearSubscriptionRequest(BaseModel):
    reason: Optional[str] = Field(default=None, description="Admin's free-text note for this revert")


@router.post("/users/{user_id}/subscription/clear")
async def clear_user_subscription(
    user_id: str,
    body: ClearSubscriptionRequest = ClearSubscriptionRequest(),
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Revert a user to free — the undo for /subscription/set (e.g. the wrong tier was picked)."""
    billing_id = await _resolve_billing_id(user_id, db)
    wallet = await credit_service.admin_clear_subscription(billing_id, notes=body.reason)
    return {
        "user_id": user_id,
        "subscription_tier": wallet.subscription_tier,
        "credits_balance": wallet.credits_remaining,
    }


@router.post("/users/{user_id}/trial/adjust")
async def adjust_user_trial_credits(
    user_id: str,
    body: CreditAdjustRequest,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Adjust a user's remaining trial credits by a signed amount, floored at 0."""
    billing_id = await _resolve_billing_id(user_id, db)
    try:
        status = await trial_service.admin_adjust_trial_credits(billing_id, body.amount, notes=body.reason)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return status


@router.post("/users/{user_id}/trial/expire")
async def expire_user_trial(
    user_id: str,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Force-expire a user's trial (credits_remaining=0, trial_used=True)."""
    billing_id = await _resolve_billing_id(user_id, db)
    try:
        status = await trial_service.admin_expire_trial(billing_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return status


@router.get("/stats")
async def get_admin_stats(
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db)
):
    """
    Get overall platform statistics
    Admin only endpoint
    """
    from datetime import timedelta

    # Total users
    total_users = await db["users"].count_documents({})

    # Users in last 7 days
    seven_days_ago = datetime.utcnow() - timedelta(days=7)
    new_users_7d = await db["users"].count_documents({"created_at": {"$gte": seven_days_ago}})

    # Users in last 30 days
    thirty_days_ago = datetime.utcnow() - timedelta(days=30)
    new_users_30d = await db["users"].count_documents({"created_at": {"$gte": thirty_days_ago}})

    # Users by subscription tier (from user_credits collection)
    subscription_stats = {}
    async for doc in db["user_credits"].aggregate([
        {"$group": {"_id": "$subscription_tier", "count": {"$sum": 1}}}
    ]):
        tier = doc["_id"] or "free"
        subscription_stats[tier] = doc["count"]

    # Total content generated
    total_content = await db["generated_content"].count_documents({})

    # Total brand profiles
    total_brands = await db["brand_profiles"].count_documents({})

    # Total workspaces
    total_workspaces = await db["workspaces"].count_documents({})

    return {
        "total_users": total_users,
        "new_users_7d": new_users_7d,
        "new_users_30d": new_users_30d,
        "subscription_stats": subscription_stats,
        "total_content": total_content,
        "total_brands": total_brands,
        "total_workspaces": total_workspaces,
    }


@router.get("/alerts")
async def list_platform_alerts(
    include_dismissed: bool = False,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Platform-wide operational alerts (app/services/platform_alerts.py) —
    infrastructure/account failures like the OpenAI account running out of
    credit, not per-user issues. Shown on the Admin dashboard so this is
    found by looking at a page an admin already opens, not by waiting for a
    user to complain or by someone remembering to check a separate tool."""
    from app.services import platform_alerts
    alerts = await platform_alerts.list_alerts(db, include_dismissed=include_dismissed)
    return {"alerts": alerts}


@router.post("/alerts/{kind}/dismiss")
async def dismiss_platform_alert(
    kind: str,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Marks it fixed. If the same failure happens again later, raise_alert
    clears this and emails again — dismissing isn't a permanent mute."""
    from app.services import platform_alerts
    result = await platform_alerts.dismiss_alert(db, kind)
    if result is None:
        raise HTTPException(status_code=404, detail="No alert of that kind found")
    return {"alert": result}


@router.get("/users/export/emails")
async def export_user_emails(
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db)
):
    """
    Export all user emails
    Admin only endpoint
    """
    cursor = db["users"].find({}, {"email": 1, "first_name": 1, "last_name": 1, "created_at": 1}).sort("created_at", -1)
    emails = []

    async for user in cursor:
        emails.append({
            "email": user.get("email"),
            "name": f"{user.get('first_name', '')} {user.get('last_name', '')}".strip() or "N/A",
            "registered_at": user.get("created_at"),
        })

    return {
        "emails": emails,
        "total": len(emails)
    }


# ── Brand-profile integrity scan (read-only) ──────────────────────────────────
# Diagnoses the historical cross-brand data leak (fixed in
# services/brand_profile_service.py — a bare {"user_id": user_id} query used to
# match ANY of a user's brand_profiles docs instead of the one actually requested).
# The code fix stops NEW corruption; documents already overwritten before the fix
# shipped are still wrong and need identifying here, then repairing separately.
# This endpoint only reads — it changes nothing.

_IDENTITY_FIELDS = [
    "brand_name", "industry", "website", "tagline", "product_description",
    "target_audience", "primary_goal",
]


@router.get("/brand-profiles/integrity-scan")
async def brand_profile_integrity_scan(
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Two independent signals, both reported (a profile can trip either or both):

    1. name_mismatch — brand_profiles.brand_name doesn't match the brand's real
       name in brand_accounts for the SAME brand_id. Strong evidence this document
       was written for a different brand and never corrected.
    2. shared_content — two or more DIFFERENT brand_ids under the same user_id
       have byte-identical identity fields (name/industry/tagline/etc). Two
       genuinely independent brands don't naturally end up identical; this is the
       exact fingerprint of the old bug (one document silently serving several
       brands).
    """
    brands_by_id = {}
    async for b in db["brand_accounts"].find({}, {"brand_id": 1, "name": 1, "owner_user_id": 1}):
        brands_by_id[b["brand_id"]] = b

    profiles = []
    async for p in db["brand_profiles"].find({}):
        p["_id"] = str(p["_id"])
        profiles.append(p)

    name_mismatches = []
    for p in profiles:
        bid = p.get("brand_id")
        if not bid or bid not in brands_by_id:
            continue
        real_name = (brands_by_id[bid].get("name") or "").strip().lower()
        stored_name = (p.get("brand_name") or "").strip().lower()
        if real_name and stored_name and real_name != stored_name:
            name_mismatches.append({
                "brand_id": bid,
                "user_id": p.get("user_id"),
                "brand_real_name": brands_by_id[bid].get("name"),
                "profile_stored_name": p.get("brand_name"),
                "profile_updated_at": str(p.get("updated_at")),
            })

    by_user = {}
    for p in profiles:
        uid = p.get("user_id")
        if uid:
            by_user.setdefault(uid, []).append(p)

    shared_content_groups = []
    for uid, user_profiles in by_user.items():
        if len(user_profiles) < 2:
            continue
        by_signature = {}
        for p in user_profiles:
            sig = tuple((p.get(f) or "") for f in _IDENTITY_FIELDS)
            by_signature.setdefault(sig, []).append(p)
        for sig, group in by_signature.items():
            distinct_brand_ids = {p.get("brand_id") for p in group}
            if len(group) > 1 and len(distinct_brand_ids) > 1 and any(sig):
                shared_content_groups.append({
                    "user_id": uid,
                    "shared_brand_name": sig[0],
                    "affected_brand_ids": sorted(distinct_brand_ids),
                    "count": len(group),
                })

    return {
        "status": True,
        "total_profiles_scanned": len(profiles),
        "name_mismatches": name_mismatches,
        "name_mismatch_count": len(name_mismatches),
        "shared_content_groups": shared_content_groups,
        "shared_content_group_count": len(shared_content_groups),
    }


# ── Access codes — admin-generated partner/comp codes (e.g. "ASA26") ──────────
# Generic and reusable: an admin can create a new code for any plan/duration
# at any time and hand it to anybody. Each redeemer gets their own 60-day (or
# whatever duration_days the code specifies) access window starting from
# THEIR OWN redemption date — see billing_router.py's redeem endpoint for
# where that actually gets granted. This section only creates/lists/manages
# the codes themselves.

def _generate_code(length: int = 8) -> str:
    alphabet = string.ascii_uppercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _send_access_code_email(to_email: str, code: str, tier: dict, duration_days: int, label: str) -> None:
    """Fire-and-forget — a mail failure must never block the admin's request
    or a redemption flow. Only ever called for an ASSIGNED code, so the
    email's "this code is reserved for you" framing is always accurate."""
    app_url = (settings.WEB_APP_URL or "https://www.urisocial.com").strip("'\"")
    asyncio.ensure_future(email_service.send_email(
        to_email=to_email,
        subject=f"Your free {tier.get('name', tier.get('tier_id', 'plan'))} access code — URI Social",
        template_name="coupon_code",
        template_vars={
            "code": code,
            "plan_name": tier.get("name", tier.get("tier_id", "")),
            "duration_days": duration_days,
            "label": label or None,
            "app_url": app_url,
        },
    ))


@router.post("/access-codes")
async def create_access_code(
    body: CreateAccessCodeRequest,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Create a new redeemable access code. Rejects a duplicate explicit
    code; auto-generates a unique one if none was given."""
    tier = await db["subscription_tiers"].find_one({"tier_id": body.plan_tier_id})
    if not tier:
        raise HTTPException(status_code=404, detail=f"No subscription tier '{body.plan_tier_id}'")

    if body.code:
        code = body.code.strip().upper()
        if await db["access_codes"].find_one({"code": code}):
            raise HTTPException(status_code=409, detail=f"Code '{code}' already exists")
    else:
        code = _generate_code()
        while await db["access_codes"].find_one({"code": code}):
            code = _generate_code()

    acting_email = (admin_user.get("claims", {}) or {}).get("email", "unknown")
    assigned_emails = sorted({e.strip().lower() for e in (body.assigned_emails or []) if e.strip()})
    access_code = AccessCode(
        code=code,
        plan_tier_id=body.plan_tier_id,
        duration_days=body.duration_days,
        max_redemptions=body.max_redemptions,
        expires_at=body.expires_at,
        label=body.label,
        assigned_emails=assigned_emails,
        created_by=acting_email,
    )
    await db["access_codes"].insert_one(access_code.dict())
    result = access_code.dict()
    result["assigned_count"] = len(assigned_emails)
    result["redeemed_count"] = 0
    result["status"] = "pending" if assigned_emails else "unassigned"
    emails_sent = 0
    if assigned_emails and body.send_email:
        for target in assigned_emails:
            try:
                _send_access_code_email(target, code, tier, body.duration_days, body.label)
                emails_sent += 1
            except Exception as e:
                print(f"⚠️ Access code email failed to queue for {target}: {e}")
    result["emails_sent"] = emails_sent
    return result


@router.get("/access-codes")
async def list_access_codes(
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Every code, each enriched with a computed status — this is what makes
    an assignment's progress visible at a glance, not just discoverable by
    opening the code's detail panel:
    - unassigned: a shared code, anyone with it can redeem
    - pending: assigned to a roster, nobody on it has redeemed yet
    - partially_redeemed: some but not all of the roster has redeemed
    - fully_redeemed: everyone on the roster has redeemed
    """
    codes = []
    async for doc in db["access_codes"].find({}, {"_id": 0}).sort("created_at", -1):
        # Some codes predate the single-email -> roster migration (commit
        # 8438595e) and were never backfilled, so they still carry the old
        # assigned_to_email field instead of assigned_emails. Recover that
        # assignment here rather than returning an empty roster and losing
        # it from view, and always set assigned_emails explicitly — doc is
        # the raw Mongo document, which omits the key entirely when it was
        # never written, and the frontend assumes it's always an array.
        legacy_email = doc.get("assigned_to_email")
        assigned_emails = doc.get("assigned_emails") or ([legacy_email] if legacy_email else [])
        doc["assigned_emails"] = assigned_emails
        redeemed_count = doc.get("redemption_count", 0)
        doc["assigned_count"] = len(assigned_emails)
        doc["redeemed_count"] = redeemed_count
        if not assigned_emails:
            doc["status"] = "unassigned"
        elif redeemed_count == 0:
            doc["status"] = "pending"
        elif redeemed_count < len(assigned_emails):
            doc["status"] = "partially_redeemed"
        else:
            doc["status"] = "fully_redeemed"
        codes.append(doc)
    return {"codes": codes, "count": len(codes)}


@router.get("/access-codes/{code}/redemptions")
async def list_access_code_redemptions(
    code: str,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Who redeemed this code and when their access window started/ends —
    joined against the users collection for a human-readable email per row.
    ALSO includes one synthetic row per assigned email that hasn't redeemed
    yet (effective_status "not_redeemed", no user_id) — so an assigned
    roster of 20 shows as 20 rows from the moment it's created, not just
    the subset who happened to redeem already.

    Each real redemption's row also gets an `effective_status`, computed
    here rather than trusting `revoked_at` alone: a redemption can stop
    being someone's actual current grant WITHOUT ever being marked
    revoked_at — e.g. this code was superseded before the no-double-
    redeeming guard existed, or the person has since moved to a real paid
    subscription some other way. Without this, the admin panel can show a
    code as "Revoked" while a redemption of it still reads "Active" (or the
    reverse), which is confusing/wrong even though each field is
    individually accurate."""
    code = code.strip().upper()
    # Not a 404 when missing: a deleted code's redemptions stay queryable
    # for audit (see delete_access_code) — just nothing to merge a roster
    # from in that case.
    access_code = await db["access_codes"].find_one({"code": code}, {"_id": 0}) or {}
    now = datetime.utcnow()
    redemptions = []
    redeemed_emails_lower = set()
    async for r in db["access_code_redemptions"].find({"code": code}, {"_id": 0}).sort("redeemed_at", -1):
        user = await db["users"].find_one({"userId": r["user_id"]}, {"email": 1})
        email = (user or {}).get("email")
        if email:
            redeemed_emails_lower.add(email.lower())
        wallet = await db["user_credits"].find_one(
            {"user_id": r["user_id"]}, {"subscription_tier": 1, "subscription_source": 1}
        )
        is_current_grant = bool(
            wallet
            and wallet.get("subscription_source") == "access_code"
            and wallet.get("subscription_tier") == r.get("plan_tier_id")
        )
        if r.get("revoked_at"):
            effective_status = "revoked"
        elif r.get("access_end") and r["access_end"] <= now:
            effective_status = "lapsed"
        elif not is_current_grant:
            # Not revoked, not lapsed by date, yet no longer what's actually
            # governing this person's wallet — something else took over
            # without going through a tracked revoke/exhaustion path.
            effective_status = "superseded"
        else:
            effective_status = "active"
        redemptions.append({**r, "email": email, "effective_status": effective_status})

    legacy_email = access_code.get("assigned_to_email")
    for assigned_email in access_code.get("assigned_emails") or ([legacy_email] if legacy_email else []):
        if assigned_email.lower() not in redeemed_emails_lower:
            redemptions.append({
                "code": code,
                "user_id": None,
                "email": assigned_email,
                "plan_tier_id": access_code["plan_tier_id"],
                "access_start": None,
                "access_end": None,
                "previous_subscription_tier": None,
                "redeemed_at": None,
                "revoked_at": None,
                "revocation_reason": None,
                "effective_status": "not_redeemed",
            })
    return {"code": code, "redemptions": redemptions, "count": len(redemptions)}


@router.post("/access-codes/{code}/redemptions/{user_id}/restore")
async def restore_access_code_redemption(
    code: str,
    user_id: str,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """The counterpart to revoke, but for ONE specific redeemer rather than
    the whole code — for when an admin decides a revoke (or an exhaustion)
    was a mistake, or wants to give someone a fresh window. Grants a full
    duration_days allocation of the code's plan starting now (not a resumed
    countdown from the old access_end) and clears this redemption's
    revoked_at/revocation_reason. Blocked if the person currently has a
    DIFFERENT comp grant still active — that has to end first, same rule
    as redeeming a fresh code."""
    code = code.strip().upper()
    access_code = await db["access_codes"].find_one({"code": code})
    if not access_code:
        raise HTTPException(status_code=404, detail=f"Code '{code}' not found")
    redemption = await db["access_code_redemptions"].find_one({"code": code, "user_id": user_id})
    if not redemption:
        raise HTTPException(status_code=404, detail="No redemption of this code by this user")

    tier = await db["subscription_tiers"].find_one({"tier_id": access_code["plan_tier_id"]})
    if not tier:
        raise HTTPException(status_code=500, detail=f"Plan '{access_code['plan_tier_id']}' no longer exists")

    wallet = await db["user_credits"].find_one({"user_id": user_id})
    has_different_active_comp_grant = (
        wallet
        and wallet.get("subscription_source") == "access_code"
        and wallet.get("subscription_tier")
        and wallet.get("subscription_tier") != access_code["plan_tier_id"]
        and (not wallet.get("end_date") or wallet["end_date"] > datetime.utcnow())
    )
    if has_different_active_comp_grant:
        raise HTTPException(
            status_code=400,
            detail=(
                f"This person has a different active comp {wallet.get('subscription_tier')} plan — "
                "that has to end or run out before you can restore this one."
            ),
        )

    now = datetime.utcnow()
    access_end = now + timedelta(days=access_code["duration_days"])
    await db["user_credits"].update_one(
        {"user_id": user_id},
        {
            "$set": {
                "subscription_tier": access_code["plan_tier_id"],
                "subscription_credits": tier.get("credits_monthly", tier.get("credits", 0)),
                "subscription_source": "access_code",
                "billing_cycle": "monthly",
                "start_date": now,
                "end_date": access_end,
                "next_renewal": None,
                "updated_at": now,
            },
            "$setOnInsert": {
                "user_id": user_id, "bonus_credits": 0, "frozen_credits": 0, "credits_used": 0, "created_at": now,
            },
        },
        upsert=True,
    )
    await db["access_code_redemptions"].update_one(
        {"code": code, "user_id": user_id},
        {"$set": {
            "revoked_at": None, "revocation_reason": None,
            "access_start": now, "access_end": access_end,
        }},
    )
    return {"restored": True, "user_id": user_id, "access_end": access_end.isoformat()}


@router.post("/access-codes/{code}/redemptions/{user_id}/revoke")
async def revoke_access_code_redemption(
    code: str,
    user_id: str,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """The counterpart to restore, and to a whole-code revoke — this cuts
    off ONE specific redeemer while leaving the code itself active and
    everyone else redeemed on it untouched. For a shared code's abuse case
    or an assigned roster where one person needs to be pulled without
    disturbing the rest."""
    code = code.strip().upper()
    access_code = await db["access_codes"].find_one({"code": code})
    if not access_code:
        raise HTTPException(status_code=404, detail=f"Code '{code}' not found")
    redemption = await db["access_code_redemptions"].find_one({"code": code, "user_id": user_id})
    if not redemption:
        raise HTTPException(status_code=404, detail="No redemption of this code by this user")
    if redemption.get("revoked_at"):
        raise HTTPException(status_code=400, detail="Already revoked")
    revoked = await credit_service.revoke_one_redemption(code, user_id)
    if not revoked:
        raise HTTPException(
            status_code=400,
            detail="This redemption is no longer the user's active grant — nothing to revoke",
        )
    return {"revoked": True, "user_id": user_id}


@router.patch("/access-codes/{code}")
async def update_access_code(
    code: str,
    body: UpdateAccessCodeRequest,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Revoke a code early (is_active=False), edit its label, or replace its
    whole assigned roster (pass [] to clear it back to a shared/open code).
    Does not touch duration_days/plan_tier_id — those are snapshotted onto
    each redemption at redeem time, so editing them here never retroactively
    changes access someone already has. Removing someone from the roster
    only blocks FUTURE redemption by that email — it does not revoke access
    they've already redeemed; use the per-user revoke endpoint for that."""
    updates = {k: v for k, v in body.dict(exclude_none=True).items()}
    if not updates:
        raise HTTPException(status_code=400, detail="No fields to update")
    if "assigned_emails" in updates:
        updates["assigned_emails"] = sorted({e.strip().lower() for e in updates["assigned_emails"] if e.strip()})
    code = code.strip().upper()
    result = await db["access_codes"].update_one({"code": code}, {"$set": updates})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail=f"Code '{code}' not found")

    revoked_user_ids: List[str] = []
    if updates.get("is_active") is False:
        # A deliberate revoke means "stop this now" — cut off anyone
        # CURRENTLY benefiting from it too, not just future redemptions.
        revoked_user_ids = await credit_service.revoke_comp_grants_for_code(code)

    updated = await db["access_codes"].find_one({"code": code}, {"_id": 0})
    legacy_email = updated.get("assigned_to_email")
    assigned_emails = updated.get("assigned_emails") or ([legacy_email] if legacy_email else [])
    updated["assigned_emails"] = assigned_emails
    redeemed_count = updated.get("redemption_count", 0)
    updated["assigned_count"] = len(assigned_emails)
    updated["redeemed_count"] = redeemed_count
    if not assigned_emails:
        updated["status"] = "unassigned"
    elif redeemed_count == 0:
        updated["status"] = "pending"
    elif redeemed_count < len(assigned_emails):
        updated["status"] = "partially_redeemed"
    else:
        updated["status"] = "fully_redeemed"
    updated["revoked_active_users"] = len(revoked_user_ids)
    return updated


@router.delete("/access-codes/{code}")
async def delete_access_code(
    code: str,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Permanently remove a code — for cleaning up a mistake or a test
    code, not the everyday "stop this" action (that's revoke, which keeps
    the code around for its audit trail). Claws back anyone currently
    benefiting from it first, same as a revoke would, so deleting the code
    can never leave a dangling active grant behind. Redemption records are
    kept for audit even though the code itself is gone."""
    code = code.strip().upper()
    existing = await db["access_codes"].find_one({"code": code})
    if not existing:
        raise HTTPException(status_code=404, detail=f"Code '{code}' not found")
    revoked_user_ids = await credit_service.revoke_comp_grants_for_code(code)
    await db["access_codes"].delete_one({"code": code})
    return {"deleted": True, "code": code, "revoked_active_users": len(revoked_user_ids)}


@router.post("/access-codes/{code}/send-email")
async def send_access_code_email(
    code: str,
    email: Optional[str] = None,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """(Re)send the code to its assigned roster — for a code created with
    emails skipped, or to nudge people who haven't redeemed yet. Pass
    `email` to resend to just that one person on the roster; omit it to
    resend to everyone on the roster at once. Only works on an assigned
    code; a shared/open code has no roster to send it to."""
    code = code.strip().upper()
    access_code = await db["access_codes"].find_one({"code": code}, {"_id": 0})
    if not access_code:
        raise HTTPException(status_code=404, detail=f"Code '{code}' not found")
    legacy_email = access_code.get("assigned_to_email")
    assigned_emails = access_code.get("assigned_emails") or ([legacy_email] if legacy_email else [])
    if not assigned_emails:
        raise HTTPException(status_code=400, detail="This code isn't assigned to anyone — add emails first")
    if email:
        target = email.strip().lower()
        if target not in [e.lower() for e in assigned_emails]:
            raise HTTPException(status_code=400, detail="That email isn't on this code's assigned list")
        targets = [target]
    else:
        targets = assigned_emails
    tier = await db["subscription_tiers"].find_one({"tier_id": access_code["plan_tier_id"]})
    if not tier:
        raise HTTPException(status_code=500, detail=f"Plan '{access_code['plan_tier_id']}' no longer exists")
    for target in targets:
        _send_access_code_email(target, code, tier, access_code["duration_days"], access_code.get("label", ""))
    return {"sent": True, "to": targets}


@router.post("/billing/sync-plans")
async def sync_subscription_plans(admin_user: dict = Depends(verify_admin)):
    """Bring the stored subscription plans in line with the prices and credits in SubscriptionService.PLANS
    (the seed only ever runs on an empty collection, so a price change never reached an existing database).
    Admin-only and idempotent: a second call changes nothing. Returns each plan that changed, from → to."""
    from app.services.SubscriptionService import subscription_service
    changed = await subscription_service.sync_tiers_to_defaults()
    return {"changed": changed}


# ── Delete an account permanently ────────────────────────────────────────────
# See app/services/account_deletion.py for what is deleted and how.

_deletion_tasks: set = set()


async def _user_for_admin(user_id: str, db) -> dict:
    from bson import ObjectId
    from bson.errors import InvalidId
    try:
        user = await db["users"].find_one({"_id": ObjectId(user_id)})
    except InvalidId:
        user = None
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user


@router.get("/users/{user_id}/deletion-preview")
async def account_deletion_preview(
    user_id: str,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Everything that would be deleted, by area and collection, and what has to
    be settled first (running ads, ad wallet money, admin rights)."""
    from app.services import account_deletion as AD
    return await AD.preview(db, await _user_for_admin(user_id, db))


@router.post("/users/{user_id}/pause-campaigns")
async def account_deletion_pause_campaigns(
    user_id: str,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Pause every running ad campaign of this account's brands on Meta/TikTok/Google."""
    from app.services import account_deletion as AD
    return await AD.pause_live_campaigns(db, await _user_for_admin(user_id, db))


class DeleteAccountRequest(BaseModel):
    mode: str = Field(..., description="everything | keep_payments")
    confirm_email: str
    # The exact ad-wallet amount the admin confirms will be lost (refunded outside Uri, or given up).
    forfeit_wallet_ngn: Optional[float] = None


@router.post("/users/{user_id}/delete")
async def delete_account_permanently(
    user_id: str,
    body: DeleteAccountRequest,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Starts the permanent deletion and returns a job id to follow
    (GET /admin/account-deletions/{job_id})."""
    from app.services import account_deletion as AD

    if body.mode not in AD.MODES:
        raise HTTPException(status_code=400, detail="mode must be 'everything' or 'keep_payments'")
    user = await _user_for_admin(user_id, db)
    if (body.confirm_email or "").strip().lower() != (user.get("email") or "").strip().lower():
        raise HTTPException(status_code=400, detail="Type the account's email exactly to confirm.")
    admin_uid = (admin_user.get("claims") or {}).get("userId")
    if admin_uid and admin_uid == (user.get("userId") or str(user["_id"])):
        raise HTTPException(status_code=400, detail="You can't delete your own account here.")
    ident = await AD.resolve_identity(db, user)
    blocking = await AD.blockers(db, ident, user, forfeit_wallet_ngn=body.forfeit_wallet_ngn)
    if blocking:
        raise HTTPException(status_code=409, detail={"message": "Settle these first.", "blockers": blocking})
    job_id = await AD.start_job(db, user, body.mode, admin_uid or "", forfeited_wallet_ngn=body.forfeit_wallet_ngn or 0)
    task = asyncio.create_task(AD.run_job(db, job_id))
    _deletion_tasks.add(task)
    task.add_done_callback(_deletion_tasks.discard)
    return {"job_id": job_id, "status": "running"}


@router.get("/account-deletions/{job_id}")
async def account_deletion_status(
    job_id: str,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    from app.services import account_deletion as AD
    job = await AD.primary(db)[AD.JOBS].find_one({"job_id": job_id}, {"_id": 0, "_identity": 0})
    if not job:
        raise HTTPException(status_code=404, detail="Deletion not found")
    job["stalled"] = AD.is_stalled(job)
    return job


@router.post("/account-deletions/{job_id}/resume")
async def account_deletion_resume(
    job_id: str,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Finish a deletion that stopped part-way (a restart, an error). Safe to repeat."""
    from app.services import account_deletion as AD
    job = await AD.primary(db)[AD.JOBS].find_one({"job_id": job_id}, {"_identity": 1, "status": 1})
    if not job:
        raise HTTPException(status_code=404, detail="Deletion not found")
    if not job.get("_identity"):
        raise HTTPException(status_code=400, detail="This deletion already finished.")
    await db[AD.JOBS].update_one({"job_id": job_id}, {"$set": {
        "status": "running", "progress": "Resuming", "updated_at": datetime.utcnow()}})
    task = asyncio.create_task(AD.run_job(db, job_id))
    _deletion_tasks.add(task)
    task.add_done_callback(_deletion_tasks.discard)
    return {"job_id": job_id, "status": "running"}


# ── Onebox plan (AI inbox) ───────────────────────────────────────────────────
# Onebox plans were only ever started by a Squad payment, so a test account, a demo or
# a customer owed an outage had no way to get AI replies back without real money
# (live 2026-12-03: the Uri test workspace's trial expired while its ad was running).

async def _onebox_workspaces(user_id: str, db: AsyncIOMotorDatabase) -> list[dict]:
    """The user's workspaces: their personal one, then any brand they own.

    user_id is the users._id the admin pages pass; workspaces are keyed by users.userId, so it
    is resolved first, as the credit and plan actions do. Using the _id as-is put a grant on a
    workspace that doesn't exist (found testing on staging, 2026-12-03)."""
    from app.models.brand_account import BrandAccount
    from bson import ObjectId
    if ObjectId.is_valid(user_id):
        user_id = await _resolve_billing_id(user_id, db)
    out = [{"workspace_id": BrandAccount.personal_brand_id(user_id), "name": "Personal workspace"}]
    async for b in db["brand_accounts"].find({"owner_user_id": user_id, "status": {"$ne": "deleted"}},
                                             {"brand_id": 1, "name": 1}):
        if b.get("brand_id") and b["brand_id"] != out[0]["workspace_id"]:
            out.append({"workspace_id": b["brand_id"], "name": b.get("name") or b["brand_id"]})
    return out


async def _owned_workspace(user_id: str, workspace_id: Optional[str], db: AsyncIOMotorDatabase) -> str:
    workspaces = await _onebox_workspaces(user_id, db)
    if not workspace_id:
        return workspaces[0]["workspace_id"]
    if workspace_id not in {w["workspace_id"] for w in workspaces}:
        raise HTTPException(status_code=404, detail="That workspace doesn't belong to this user.")
    return workspace_id


@router.get("/users/{user_id}/onebox")
async def get_user_onebox(
    user_id: str,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Each of the user's workspaces with its Onebox plan, plus the plans an admin can give."""
    from app.agents.inbox import onebox
    workspaces = []
    for w in await _onebox_workspaces(user_id, db):
        sub = await onebox.get_subscription(db, w["workspace_id"], create_trial=False)
        workspaces.append({**w, "plan": None if not sub else {
            "plan_id": sub.get("plan_id"), "plan_name": sub.get("plan_name"), "status": sub.get("status"),
            "allowance": sub.get("allowance"), "used": sub.get("used"),
            "period_end": sub["period_end"].isoformat() if sub.get("period_end") else None,
            "granted_by": sub.get("granted_by") or "",
        }})
    return {"workspaces": workspaces, "plans": await onebox.list_plans(db)}


class GrantOneboxPlanRequest(BaseModel):
    plan_id: str = Field(..., description="inbox_onebox_plans.plan_id, e.g. 'starter'")
    duration_days: int = Field(default=30, gt=0, le=366)
    workspace_id: Optional[str] = Field(default=None, description="Defaults to the user's personal workspace")
    reason: Optional[str] = None


@router.post("/users/{user_id}/onebox/grant")
async def grant_user_onebox_plan(
    user_id: str,
    body: GrantOneboxPlanRequest,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Start a Onebox plan for one of the user's workspaces with no payment."""
    from app.agents.inbox import onebox
    ws = await _owned_workspace(user_id, body.workspace_id, db)
    plan = next((p for p in await onebox.list_plans(db, include_inactive=True) if p["plan_id"] == body.plan_id), None)
    if not plan:
        raise HTTPException(status_code=404, detail=f"Onebox plan '{body.plan_id}' not found")
    admin_email = (admin_user.get("claims") or {}).get("email", "")
    sub = await onebox.grant_plan(db, ws, plan, body.duration_days, granted_by=admin_email, reason=body.reason or "")
    return {"workspace_id": ws, "plan_name": sub.get("plan_name"), "status": sub.get("status"),
            "period_end": sub["period_end"].isoformat()}


class EndOneboxPlanRequest(BaseModel):
    workspace_id: Optional[str] = None
    reason: Optional[str] = None


@router.post("/users/{user_id}/onebox/end")
async def end_user_onebox_plan(
    user_id: str,
    body: EndOneboxPlanRequest = EndOneboxPlanRequest(),
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """End the workspace's running Onebox period now: the undo for a grant."""
    from app.agents.inbox import onebox
    ws = await _owned_workspace(user_id, body.workspace_id, db)
    admin_email = (admin_user.get("claims") or {}).get("email", "")
    sub = await onebox.end_plan(db, ws, ended_by=admin_email, reason=body.reason or "")
    if not sub:
        raise HTTPException(status_code=404, detail="This workspace has no Onebox plan.")
    return {"workspace_id": ws, "status": sub.get("status")}


# ── Delivery: Uri's margin on Chowdeck's price (set here, no deploy) ──────────

class DeliveryMarginRequest(BaseModel):
    margin_pct: float = Field(..., ge=0, le=100)


@router.get("/delivery/config")
async def get_delivery_config(
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """The live delivery margin every quote and rider booking uses, plus the fallback it defaults to."""
    from app.agents.delivery import service as delivery
    return await delivery.get_delivery_config(db)


@router.put("/delivery/config")
async def set_delivery_config(
    body: DeliveryMarginRequest,
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Change Uri's delivery margin live. Takes effect on the next quote; nothing to redeploy."""
    from app.agents.delivery import service as delivery
    admin_email = (admin_user.get("claims") or {}).get("email", "")
    try:
        return await delivery.set_delivery_margin(db, body.margin_pct, admin_email)
    except delivery.DeliveryError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)


@router.get("/money/overview")
async def money_overview(
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Uri's money at a glance: the Chowdeck wallet balance that pays riders, the delivery fees collected
    versus what the riders cost (the delivery margin), and the 2% commission income — all in kobo. There
    is no shop-owes-Uri balance any more: the split settles both commission and delivery at payment."""
    from app.agents.delivery import overview
    from app.agents.delivery.chowdeck import default_client
    try:
        relay = default_client()
    except Exception:
        relay = None
    return await overview.admin_overview(db, relay)
