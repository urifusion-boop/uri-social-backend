import json
"""
Billing & Credit System API Router
Strictly aligned with PRICING PRD V1

Endpoints:
- POST /billing/initialize-payment - Start SQUAD checkout (PRD 6.3)
- POST /billing/credits/purchase-custom - Buy N bonus credits at ₦800/credit
- POST /billing/verify-payment - Verify transaction (PRD 6.3)
- POST /billing/webhook - SQUAD callback (PRD 6.3)
- GET /billing/credits/balance - Get current balance (PRD 7.1)
- GET /billing/credits/transactions - Transaction history (PRD 9)
- GET /billing/subscription/current - Current subscription (PRD 6.1)
- GET /billing/subscription/tiers - Available plans (PRD 5)
- POST /billing/subscription/cancel - Cancel subscription (PRD 13)
"""
from app.services.PaymentService import WebhookSignatureError
from fastapi import APIRouter, Depends, HTTPException, Request, Header
from typing import Optional, List
from datetime import datetime, timedelta
from app.core.auth_bearer import JWTBearer
from app.domain.models.billing_models import (
    InitializePaymentRequest,
    InitializePaymentResponse,
    VerifyPaymentRequest,
    PurchaseCustomCreditsRequest,
    CreditBalanceResponse,
    SubscriptionResponse,
    SubscriptionTier,
    RedeemAccessCodeRequest,
    AccessCodeRedemption,
)
from app.services.CreditService import credit_service
from app.services.SubscriptionService import subscription_service
from app.services.PaymentService import payment_service
from app.services.TrialService import trial_service
from app.domain.models.billing_models import TrialStatusResponse

router = APIRouter(prefix="/billing", tags=["Billing"])


# ==================== HELPER: Extract User ID from JWT ====================

def get_user_id(jwt_payload: dict = Depends(JWTBearer())) -> str:
    """Extract user_id from JWT payload"""
    claims = jwt_payload.get("claims", {})
    user_id = claims.get("userId")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token: user_id not found")
    return user_id


def get_user_email(jwt_payload: dict = Depends(JWTBearer())) -> str:
    """Extract email from JWT payload"""
    claims = jwt_payload.get("claims", {})
    email = claims.get("email")
    if not email:
        raise HTTPException(status_code=401, detail="Invalid token: email not found")
    return email


# ==================== PRD 6.3: Payment Flow ====================

@router.post("/initialize-payment", response_model=InitializePaymentResponse)
async def initialize_payment(
    body: InitializePaymentRequest,
    user_id: str = Depends(get_user_id),
    user_email: str = Depends(get_user_email)
):
    """
    Initialize SQUAD payment checkout with billing cycle support
    PRD: Subscription Plan Upgrade (Multi-Duration with 5% Bulk Discount)
    Sections 6.3 & 8.1: Payment Flow + Billing Cycle Selection
    1. User selects plan and billing cycle
    2. Payment processed via SQUAD with correct multi-duration pricing
    3. Returns checkout URL
    """
    try:
        result = await payment_service.initialize_payment(
            user_id=user_id,
            tier_id=body.tier_id,
            user_email=user_email,
            billing_cycle=body.billing_cycle,  # PRD 8.1: Pass billing cycle
            currency=body.currency,  # Multi-currency support (NGN or USD)
            test_amount=body.test_amount,
            test_credits=body.test_credits
        )
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Payment initialization failed: {str(e)}")


@router.post("/credits/purchase-custom", response_model=InitializePaymentResponse)
async def purchase_custom_credits(
    body: PurchaseCustomCreditsRequest,
    user_id: str = Depends(get_user_id),
    user_email: str = Depends(get_user_email)
):
    """
    Buy an arbitrary quantity of bonus credits, in naira (the Starter plan's rate per credit) or
    in dollars at the live equivalent the billing page shows.
    Credits are added as bonus_credits (never expire) once payment verifies —
    see PaymentService.initialize_custom_credit_payment / _complete_custom_credit_purchase.
    Reuses the same SQUAD checkout + verify/webhook flow as subscription payments.
    """
    try:
        result = await payment_service.initialize_custom_credit_payment(
            user_id=user_id,
            user_email=user_email,
            quantity=body.quantity,
            currency=body.currency,
        )
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Payment initialization failed: {str(e)}")


@router.post("/verify-payment")
async def verify_payment(
    body: VerifyPaymentRequest,
    user_id: str = Depends(get_user_id)
):
    """
    Verify payment status with SQUAD
    PRD 6.3: On success: Assign credits, Activate subscription
    Frontend polls this after redirect from SQUAD
    """
    try:
        is_verified = await payment_service.verify_payment(body.transaction_ref)

        if is_verified:
            return {
                "status": True,
                "responseCode": 200,
                "responseMessage": "Payment verified successfully",
                "responseData": {
                    "verified": True,
                    "transaction_ref": body.transaction_ref
                }
            }
        else:
            return {
                "status": False,
                "responseCode": 400,
                "responseMessage": "Payment verification failed or pending",
                "responseData": {
                    "verified": False,
                    "transaction_ref": body.transaction_ref
                }
            }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Verification failed: {str(e)}")


@router.post("/webhook")
async def squad_webhook(
    request: Request,
    x_squad_encrypted_body: Optional[str] = Header(None),
    x_squad_signature: Optional[str] = Header(None),
):
    """
    SQUAD webhook callback
    PRD 6.3: SQUAD sends webhook to verify payment
    This endpoint should be publicly accessible (no JWT required)
    """
    try:
        # The signature covers the exact bytes Squad sent, so read them before parsing.
        raw_body = await request.body()
        payload = json.loads(raw_body or b"{}")

        # Squad has one webhook address per account: a customer's payment for an order goes to the checkout.
        from app.agents.checkout.payments import flow
        from app.core.primary_db import primary
        from app.database import get_db
        if await flow.heard(primary(get_db()), payload):
            return {"status": True, "responseCode": 200, "responseMessage": "Webhook processed successfully"}

        try:
            success = await payment_service.handle_webhook(
                payload=payload,
                # Squad's documented header; the old name is still accepted.
                signature=x_squad_encrypted_body or x_squad_signature,
                raw_body=raw_body,
            )
        except WebhookSignatureError:
            raise HTTPException(status_code=401, detail="Invalid webhook signature")

        if success:
            return {
                "status": True,
                "responseCode": 200,
                "responseMessage": "Webhook processed successfully"
            }
        else:
            return {
                "status": False,
                "responseCode": 400,
                "responseMessage": "Webhook processing failed"
            }

    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Webhook error: {str(e)}")


# ==================== PRD 7.1: User Wallet / Credit Balance ====================

@router.get("/credits/balance", response_model=CreditBalanceResponse)
async def get_credit_balance(user_id: str = Depends(get_user_id)):
    """
    Get user's current credit balance
    PRD 7.1: User Wallet (total_credits, credits_used, credits_remaining)
    PRD 7.3: Low Credit Warning when credits ≤ 3
    """
    try:
        print(f"🔍 GET /credits/balance - user_id: {user_id}")
        balance = await credit_service.get_credit_balance(user_id)
        print(f"💰 Balance for {user_id}: {balance.credits_remaining} credits remaining")
        return balance
    except Exception as e:
        print(f"❌ Error getting balance for user {user_id}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to get balance: {str(e)}")


@router.get("/credits/transactions")
async def get_credit_transactions(
    limit: int = 50,
    user_id: str = Depends(get_user_id)
):
    """
    Get user's credit transaction history
    PRD 11: Must log all credit usage events
    """
    try:
        transactions = await credit_service.get_transaction_history(user_id, limit)
        return {
            "status": True,
            "responseCode": 200,
            "responseMessage": "Transaction history retrieved",
            "responseData": transactions
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get transactions: {str(e)}")


# ==================== PRD 6.1: Subscription Management ====================

@router.get("/subscription/current", response_model=SubscriptionResponse)
async def get_current_subscription(user_id: str = Depends(get_user_id)):
    """
    Get user's current active subscription
    PRD 6.1: Subscription details
    """
    try:
        subscription = await subscription_service.get_current_subscription(user_id)

        if not subscription:
            raise HTTPException(
                status_code=404,
                detail="No active subscription found"
            )

        return subscription
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get subscription: {str(e)}")


@router.get("/subscription/tiers", response_model=List[SubscriptionTier])
async def get_subscription_tiers():
    """
    Get all available subscription tiers
    PRD Section 5: Plan Structure
    Plans and prices come from SubscriptionService.PLANS (synced into subscription_tiers).
    - Custom: credits at the Starter plan's rate
    """
    try:
        tiers = await subscription_service.get_all_tiers(active_only=True)

        # DEBUG: Log tier data being returned
        print(f"🎯 [API] Returning {len(tiers)} tiers")
        for tier in tiers:
            print(f"🎯 [API] {tier.tier_id}: price_ngn={tier.price_ngn}, price_ngn_monthly={tier.price_ngn_monthly}, credits={tier.credits}, credits_monthly={tier.credits_monthly}")

        return tiers
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get tiers: {str(e)}")


@router.post("/subscription/cancel")
async def cancel_subscription(user_id: str = Depends(get_user_id)):
    """
    Cancel user's subscription
    PRD 13: MVP Scope allows cancellation
    Credits remain until end of billing cycle
    """
    try:
        success = await subscription_service.cancel_subscription(user_id)

        if success:
            return {
                "status": True,
                "responseCode": 200,
                "responseMessage": "Subscription cancelled successfully",
                "responseData": {
                    "cancelled": True,
                    "note": "Your remaining credits will be available until the end of your billing cycle"
                }
            }
        else:
            raise HTTPException(status_code=404, detail="No active subscription found")

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to cancel subscription: {str(e)}")


# ==================== Payment History ====================

@router.get("/payments/history")
async def get_payment_history(
    limit: int = 20,
    user_id: str = Depends(get_user_id)
):
    """
    Get user's payment transaction history
    Shows all payment attempts (completed, pending, failed)
    """
    try:
        payments = await payment_service.get_user_payment_history(user_id, limit)
        return {
            "status": True,
            "responseCode": 200,
            "responseMessage": "Payment history retrieved",
            "responseData": payments
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get payment history: {str(e)}")


# ==================== PRD 8: Credit Exhaustion Check ====================

@router.get("/credits/can-generate")
async def can_generate_content(user_id: str = Depends(get_user_id)):
    """
    Check if user can generate content (has credits)
    PRD 8: When credits = 0, block new campaign generation
    Free trial users are allowed when their trial is still active.
    """
    try:
        trial_status = await trial_service.get_trial_status(user_id)

        if trial_status.trial_active:
            return {
                "status": True,
                "responseCode": 200,
                "responseMessage": "You can generate content",
                "responseData": {
                    "can_generate": True,
                    "blocked": False,
                    "credits_remaining": trial_status.credits_remaining
                }
            }

        is_blocked = await credit_service.is_blocked(user_id)
        has_credits = await credit_service.check_sufficient_credits(user_id)

        if is_blocked or not has_credits:
            return {
                "status": False,
                "responseCode": 402,
                "responseMessage": "You've run out of credits. Upgrade to continue.",
                "responseData": {
                    "can_generate": False,
                    "blocked": True
                }
            }
        else:
            balance = await credit_service.get_credit_balance(user_id)
            return {
                "status": True,
                "responseCode": 200,
                "responseMessage": "You can generate content",
                "responseData": {
                    "can_generate": True,
                    "blocked": False,
                    "credits_remaining": balance.credits_remaining
                }
            }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to check status: {str(e)}")


# ==================== Squad Mode Management (Admin) ====================

@router.get("/squad/mode")
async def get_squad_mode(user_id: str = Depends(get_user_id)):
    """
    Get current Squad payment mode (sandbox or live)
    Returns the active mode and available credentials
    """
    try:
        from app.core.config import settings
        from app.database import get_db

        db = get_db()

        # Check database override first
        settings_doc = await db["app_settings"].find_one({"setting": "squad_mode"})
        if settings_doc and settings_doc.get("value") in ["sandbox", "live"]:
            current_mode = settings_doc["value"]
        else:
            current_mode = getattr(settings, 'SQUAD_MODE', 'sandbox').lower()

        has_sandbox = bool(getattr(settings, 'SQUAD_SANDBOX_SECRET_KEY', None))
        has_live = bool(getattr(settings, 'SQUAD_LIVE_SECRET_KEY', None))

        return {
            "status": True,
            "responseCode": 200,
            "responseMessage": "Squad mode retrieved",
            "responseData": {
                "current_mode": current_mode,
                "available_modes": {
                    "sandbox": has_sandbox,
                    "live": has_live
                }
            }
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get Squad mode: {str(e)}")


@router.post("/squad/mode")
async def set_squad_mode(
    request: Request,
    user_id: str = Depends(get_user_id)
):
    """
    Switch Squad payment mode (sandbox or live)
    NO SERVER RESTART REQUIRED - changes take effect immediately!
    Saves mode to database and all future payments will use the new mode.
    """
    try:
        from app.core.config import settings
        from app.database import get_db
        from datetime import datetime

        db = get_db()
        body = await request.json()
        new_mode = body.get("mode", "").lower()

        if new_mode not in ["sandbox", "live"]:
            raise HTTPException(
                status_code=400,
                detail="Invalid mode. Must be 'sandbox' or 'live'"
            )

        # Save mode to database (instant switch!)
        await db["app_settings"].update_one(
            {"setting": "squad_mode"},
            {
                "$set": {
                    "setting": "squad_mode",
                    "value": new_mode,
                    "updated_at": datetime.utcnow(),
                    "updated_by": user_id
                }
            },
            upsert=True
        )

        return {
            "status": True,
            "responseCode": 200,
            "responseMessage": f"✅ Squad mode switched to {new_mode.upper()} successfully! Changes take effect immediately.",
            "responseData": {
                "new_mode": new_mode,
                "requires_restart": False,
                "instant_switch": True,
                "warning": "LIVE MODE will process real payments!" if new_mode == "live" else "SANDBOX MODE is for testing only"
            }
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to set Squad mode: {str(e)}")


# ==================== Free Trial System (PRD V1) ====================

@router.get("/trial/status")
async def get_trial_status(user_id: str = Depends(get_user_id)):
    """
    Get user's free trial status
    PRD 5.3: Expiry check on login, content generation
    PRD 4.2: trial_active = current_time < trial_end_date AND credits_remaining > 0
    """
    try:
        status = await trial_service.get_trial_status(user_id)
        return {
            "status": True,
            "responseCode": 200,
            "responseMessage": "Trial status retrieved",
            "responseData": status.dict(),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get trial status: {str(e)}")


@router.post("/trial/activate")
async def activate_trial(user_id: str = Depends(get_user_id)):
    """
    Manually activate free trial (if not auto-activated on signup)
    PRD 8: One trial per user — prevents duplicate activation
    """
    try:
        has_used = await trial_service.has_used_trial(user_id)
        if has_used:
            status = await trial_service.get_trial_status(user_id)
            return {
                "status": True,
                "responseCode": 200,
                "responseMessage": "Trial already used",
                "responseData": status.dict(),
            }

        status = await trial_service.activate_trial(user_id)
        return {
            "status": True,
            "responseCode": 201,
            "responseMessage": "Trial activated successfully",
            "responseData": status.dict(),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to activate trial: {str(e)}")


@router.get("/trial/can-generate")
async def trial_can_generate(user_id: str = Depends(get_user_id)):
    """
    Check if trial user can generate content
    PRD 5.4: If trial inactive → block content/image generation
    """
    try:
        can = await trial_service.can_generate(user_id)
        status = await trial_service.get_trial_status(user_id)

        if not can:
            message = "Your free trial has ended. Upgrade to continue creating content."
            if status.trial_expired:
                message = "Your free trial has ended. Upgrade to keep creating."
            elif status.credits_remaining == 0:
                message = "You've used all your trial credits. Upgrade to continue."

            return {
                "status": False,
                "responseCode": 402,
                "responseMessage": message,
                "responseData": {
                    "can_generate": False,
                    "trial_expired": status.trial_expired,
                    "credits_remaining": status.credits_remaining,
                    "days_remaining": status.days_remaining,
                }
            }

        return {
            "status": True,
            "responseCode": 200,
            "responseMessage": "Trial active — you can generate content",
            "responseData": {
                "can_generate": True,
                "credits_remaining": status.credits_remaining,
                "days_remaining": status.days_remaining,
                "low_credit_warning": status.low_credit_warning,
            }
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to check trial: {str(e)}")


# ==================== Access Codes: partner/comp redemption ====================
# Admin-generated codes (e.g. "ASA26" for a partnership) — see admin_router.py
# for creation/management. This is the one user-facing endpoint: redeeming a
# code grants the code's plan for its duration_days, starting from THIS
# user's own redemption moment, not a shared expiry tied to the code.

@router.post("/access-code/redeem")
async def redeem_access_code(
    body: RedeemAccessCodeRequest,
    user_id: str = Depends(get_user_id),
    user_email: str = Depends(get_user_email),
):
    """
    Grants free access by writing the exact same wallet fields a real
    purchase would (subscription_tier/start_date/end_date), then leaves
    expiry entirely to the existing daily subscription_service.expire_subscriptions()
    sweep — no new expiry logic needed, and since next_renewal stays None,
    SQUAD is never involved and no charge can ever fire for this grant.
    """
    from app.database import get_db

    db = get_db()
    code = body.code.strip().upper()

    access_code = await db["access_codes"].find_one({"code": code})
    if not access_code:
        raise HTTPException(status_code=404, detail=f"'{code}' is not a valid code")
    if not access_code.get("is_active", True):
        raise HTTPException(status_code=400, detail="This code is no longer active")
    expires_at = access_code.get("expires_at")
    if expires_at and datetime.utcnow() > expires_at:
        raise HTTPException(status_code=400, detail="This code has expired")
    # An assigned code is a roster of personal invites, not a shared code —
    # enforced here, not just hidden in the UI, so this can't be bypassed by
    # anyone who gets hold of the code string. Case-insensitive to match how
    # each address was normalized on creation/update.
    # A handful of codes predate the single-email -> roster migration
    # (commit 8438595e) and were never backfilled, so they still carry the
    # old assigned_to_email field — without this fallback, that assignment
    # silently stops being enforced and the code becomes redeemable by
    # anyone who gets hold of the string.
    legacy_email = access_code.get("assigned_to_email")
    assigned_emails = access_code.get("assigned_emails") or ([legacy_email] if legacy_email else [])
    if assigned_emails and user_email.lower() not in [e.lower() for e in assigned_emails]:
        raise HTTPException(status_code=403, detail="This code is reserved for specific people")
    max_redemptions = access_code.get("max_redemptions")
    if max_redemptions is not None and access_code.get("redemption_count", 0) >= max_redemptions:
        raise HTTPException(status_code=400, detail="This code has reached its redemption limit")

    # One redemption per user per code — otherwise the same user could keep
    # re-redeeming to indefinitely restart their own access window.
    existing_redemption = await db["access_code_redemptions"].find_one({"code": code, "user_id": user_id})
    if existing_redemption:
        raise HTTPException(status_code=400, detail="You've already redeemed this code")

    tier_id = access_code["plan_tier_id"]
    tier = await db["subscription_tiers"].find_one({"tier_id": tier_id})
    if not tier:
        # The code outlived its plan (e.g. a tier was removed/renamed) —
        # fail loudly rather than silently granting access to nothing.
        raise HTTPException(status_code=500, detail=f"Code's plan '{tier_id}' no longer exists — contact support")

    duration_days = access_code["duration_days"]
    now = datetime.utcnow()
    access_end = now + timedelta(days=duration_days)

    existing_wallet = await credit_service.get_user_wallet(user_id)
    previous_tier = existing_wallet.subscription_tier if existing_wallet else None

    # No stacking: a comp grant is a one-time allocation, not a top-up, so
    # redeeming a second code while the first is still in effect would
    # silently overwrite (not add to) subscription_credits — discarding
    # whatever was left unused. A real PAID subscription is deliberately
    # NOT blocked here — a comp code overriding it is intended behavior.
    if (
        existing_wallet
        and existing_wallet.subscription_source == "access_code"
        and existing_wallet.subscription_tier
        and (existing_wallet.end_date is None or existing_wallet.end_date > datetime.utcnow())
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                f"You already have an active comp {existing_wallet.subscription_tier} plan with "
                f"{existing_wallet.credits_remaining} credit(s) remaining"
                + (f", valid until {existing_wallet.end_date.date()}" if existing_wallet.end_date else "")
                + ". It has to end or run out before you can redeem another code."
            ),
        )

    await credit_service.user_credits_collection.update_one(
        {"user_id": user_id},
        {
            "$set": {
                "subscription_tier": tier_id,
                "subscription_credits": tier.get("credits_monthly", tier.get("credits", 0)),
                "subscription_source": "access_code",  # flags this for the credits-exhausted auto-revoke rule
                "billing_cycle": "monthly",
                "start_date": now,
                "end_date": access_end,
                "next_renewal": None,  # comped access never auto-renews or charges
                "updated_at": now,
            },
            "$setOnInsert": {
                "user_id": user_id,
                "bonus_credits": 0,
                "frozen_credits": 0,
                "credits_used": 0,
                "created_at": now,
            },
        },
        upsert=True,
    )
    # total_credits/credits_remaining are recomputed from source fields by
    # get_user_wallet/get_credit_balance on every read — no need to set them
    # here too (see CreditService.get_user_wallet's own recompute comment).

    await db["access_code_redemptions"].insert_one(
        AccessCodeRedemption(
            code=code,
            user_id=user_id,
            plan_tier_id=tier_id,
            access_start=now,
            access_end=access_end,
            previous_subscription_tier=previous_tier,
            redeemed_at=now,
        ).dict()
    )
    await db["access_codes"].update_one({"code": code}, {"$inc": {"redemption_count": 1}})

    return {
        "status": True,
        "responseCode": 200,
        "responseMessage": f"Code redeemed — {tier.get('name', tier_id)} access active for {duration_days} days",
        "responseData": {
            "plan_tier_id": tier_id,
            "plan_name": tier.get("name", tier_id),
            "access_start": now.isoformat(),
            "access_end": access_end.isoformat(),
            "duration_days": duration_days,
        },
    }
