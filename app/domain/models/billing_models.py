"""
Billing and Credit System Models
Strictly aligned with PRICING PRD V1
"""
from pydantic import BaseModel, Field
from typing import List, Optional, Literal
from datetime import datetime
from bson import ObjectId


class PyObjectId(ObjectId):
    """Custom ObjectId type for Pydantic"""
    @classmethod
    def __get_validators__(cls):
        yield cls.validate

    @classmethod
    def validate(cls, v):
        if not ObjectId.is_valid(v):
            raise ValueError("Invalid ObjectId")
        return ObjectId(v)

    @classmethod
    def __modify_schema__(cls, field_schema):
        field_schema.update(type="string")


# ==================== USER CREDIT WALLET ====================
# PRD Section 7.1: Each user must have total_credits, credits_used, credits_remaining

class UserCreditWallet(BaseModel):
    """
    User credit balance tracking with multi-duration billing support
    PRD: Subscription Plan Upgrade (Multi-Duration with 5% Bulk Discount)
    Sections 7.1 & 8.1 & 8.3: User Wallet + Billing Cycle + Subscription Lifecycle

    Credits are tracked separately:
    - subscription_credits: Subscription credits (consumed FIRST, reset on renewal)
    - bonus_credits: One-time bonus credits (consumed SECOND, never expire)

    Consumption order ensures subscription credits are used before expiry.
    """
    user_id: str = Field(..., description="Reference to users collection")

    # Bonus credits (consumed second, preserved on renewal, never expire)
    bonus_credits: int = Field(default=0, description="One-time bonus credits (consumed after subscription)")

    # Subscription credits (consumed first, reset on renewal)
    subscription_credits: int = Field(default=0, description="Subscription credits (consumed first)")

    # Frozen credits (expired/unusable until resubscription, but visible)
    frozen_credits: int = Field(default=0, description="Credits frozen due to subscription lapse (visible but unusable)")

    # Legacy/computed fields (for backwards compatibility)
    total_credits: int = Field(default=0, description="Total credits: bonus + subscription")
    credits_used: int = Field(default=0, description="Credits consumed in current cycle")
    credits_remaining: int = Field(default=0, description="Calculated: bonus_credits + subscription_credits")

    # Subscription details
    subscription_tier: Optional[str] = Field(default=None, description="starter|growth|pro|agency|custom")
    billing_cycle: str = Field(default="monthly", description="monthly|3_months|6_months|12_months (PRD 8.1)")

    # Lifecycle tracking (PRD 8.3: Subscription Lifecycle)
    start_date: Optional[datetime] = Field(default=None, description="Subscription start date")
    end_date: Optional[datetime] = Field(default=None, description="Subscription end date (auto-expire after this)")
    next_renewal: Optional[datetime] = Field(default=None, description="Next billing cycle date")

    # Distinguishes a real paid subscription from an access-code comp grant.
    # A comp grant gets its credits_monthly allocation ONCE at redemption,
    # deliberately never refilled (next_renewal stays None so it can never
    # auto-charge) — so unlike a paid subscription, running out of credits
    # before end_date means the grant is genuinely spent, not just due for
    # its next monthly top-up. CreditService.deduct_credit checks this flag
    # to auto-revoke the tier the moment credits hit 0, rather than leaving
    # a hollow "Starter" badge with nothing usable behind it until end_date.
    subscription_source: Optional[str] = Field(
        default=None, description="'access_code' if subscription_tier came from a redeemed comp code, else None (paid)"
    )

    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)

    class Config:
        json_encoders = {ObjectId: str}
        schema_extra = {
            "example": {
                "user_id": "507f1f77bcf86cd799439011",
                "bonus_credits": 1000,
                "subscription_credits": 60,
                "total_credits": 1060,
                "credits_used": 15,
                "credits_remaining": 1045,
                "subscription_tier": "starter",
                "billing_cycle": "3_months",
                "start_date": "2026-04-01T00:00:00Z",
                "end_date": "2026-07-01T00:00:00Z",
                "next_renewal": "2026-07-01T00:00:00Z"
            }
        }


# ==================== CREDIT TRANSACTIONS ====================
# PRD Section 9: Campaign Tracking System

class CreditTransaction(BaseModel):
    """
    Credit transaction log for auditing
    Tracks all credit movements
    """
    user_id: str = Field(..., description="User who performed action")
    type: Literal["allocation", "deduction", "bonus", "refund", "trial", "admin_adjustment"] = Field(..., description="Transaction type")
    amount: int = Field(..., description="Credit amount (negative for deduction)")
    balance_before: int = Field(..., description="Credit balance before transaction")
    balance_after: int = Field(..., description="Credit balance after transaction")
    reason: Literal["subscription", "retry", "campaign_generation", "refund", "bonus", "trial", "whatsapp_content_generation", "whatsapp_graphic_generation", "upload_user_content", "custom_credit_purchase", "video_editing", "video_generation", "admin_adjustment", "blog_generation", "image_retry", "whatsapp_image_edit", "trial_credits_preserved", "image_edit"] = Field(..., description="Why credits changed")
    campaign_id: Optional[str] = Field(default=None, description="Reference to content_requests if applicable")
    retry_count: Optional[int] = Field(default=0, description="Retry number if applicable")
    notes: Optional[str] = Field(default=None, description="Free-text context — e.g. an admin's stated reason for a manual credit/trial adjustment, distinct from the fixed `reason` category")
    wallet: Optional[Literal["trial", "paid"]] = Field(default=None, description="Which balance this moved: the trial or the paid wallet. Lets a later refund go back to the wallet that was charged. Absent on records from before 7 Dec 2026.")
    created_at: datetime = Field(default_factory=datetime.utcnow)

    class Config:
        json_encoders = {ObjectId: str}
        schema_extra = {
            "example": {
                "user_id": "507f1f77bcf86cd799439011",
                "type": "deduction",
                "amount": -1,
                "balance_before": 21,
                "balance_after": 20,
                "reason": "campaign_generation",
                "campaign_id": "507f191e810c19729de860ea"
            }
        }


# ==================== SUBSCRIPTION TIERS ====================
# PRD Section 5: Plan Structure

class SubscriptionTier(BaseModel):
    """
    Subscription plan definition with multi-duration support
    PRD: Subscription Plan Upgrade (Multi-Duration with 5% Bulk Discount)
    Sections 5, 6, 7: Multi-duration subscription model with 5% discount
    """
    tier_id: str = Field(..., description="starter|growth|pro|agency|custom")
    name: str = Field(..., description="Display name")

    # Monthly pricing (base price) - NGN
    price_ngn_monthly: int = Field(..., description="Monthly price in Nigerian Naira")
    credits_monthly: int = Field(..., description="Monthly credit allocation")

    # Multi-duration pricing - NGN (calculated with 5% discount)
    price_ngn_3months: int = Field(..., description="3-month price with 5% discount")
    price_ngn_6months: int = Field(..., description="6-month price with 5% discount")
    price_ngn_12months: int = Field(..., description="12-month price with 5% discount")

    # USD pricing (multi-currency support)
    price_usd_monthly: Optional[int] = Field(default=None, description="Monthly price in US Dollars")
    price_usd_3months: Optional[int] = Field(default=None, description="3-month price with 5% discount in USD")
    price_usd_6months: Optional[int] = Field(default=None, description="6-month price with 5% discount in USD")
    price_usd_12months: Optional[int] = Field(default=None, description="12-month price with 5% discount in USD")
    # Custom credits only: one credit in USD (live rate + premium); a purchase costs
    # ceil(quantity × this) whole dollars (app/services/fx_rate.usd_total).
    price_usd_per_credit: Optional[float] = Field(default=None, description="Custom plan: one credit in USD")

    # Legacy fields for backward compatibility
    price_ngn: int = Field(..., description="Alias for price_ngn_monthly (backward compatibility)")
    credits: int = Field(..., description="Alias for credits_monthly (backward compatibility)")

    price_per_credit: int = Field(..., description="Calculated unit price based on monthly plan")
    features: list[str] = Field(default_factory=list, description="Feature list for display")
    is_active: bool = Field(default=True, description="Whether tier is available for purchase")
    created_at: datetime = Field(default_factory=datetime.utcnow)

    class Config:
        schema_extra = {
            "example": {
                "tier_id": "starter",
                "name": "Starter Plan",
                "price_ngn_monthly": 30000,
                "price_ngn_3months": 85500,
                "price_ngn_6months": 171000,
                "price_ngn_12months": 342000,
                "credits_monthly": 45,
                "price_ngn": 30000,
                "credits": 20,
                "price_per_credit": 667,
                "features": ["20 Campaigns/Month", "Basic Support"],
                "is_active": True
            }
        }


# ==================== PAYMENT TRANSACTIONS ====================
# PRD Section 6: Billing System Requirements

class PaymentTransaction(BaseModel):
    """
    Payment transaction record with billing cycle support
    PRD: Subscription Plan Upgrade (Multi-Duration with 5% Bulk Discount)
    Sections 6.3 & 8.1 & 8.2: Payment Flow + Billing Cycle + Payment Logic
    """
    user_id: str = Field(..., description="User making payment")
    transaction_ref: str = Field(..., description="SQUAD transaction reference")
    amount: int = Field(..., description="Payment amount in NGN")
    currency: str = Field(default="NGN", description="Currency code")
    status: Literal["pending", "completed", "failed"] = Field(default="pending", description="Payment status")
    payment_method: Optional[str] = Field(default=None, description="card|bank_transfer|ussd")
    gateway: str = Field(default="squad", description="Payment gateway used")

    # What this payment is for — subscription tier purchase (default, legacy
    # behavior) or a one-off custom-quantity bonus-credit top-up.
    purchase_type: Literal["subscription", "custom_credits", "onebox"] = Field(
        default="subscription", description="subscription|custom_credits|onebox"
    )

    # Only set for purchase_type="onebox" — the inbox plan bought for one workspace.
    workspace_id: Optional[str] = Field(default=None, description="Workspace the Onebox plan is for")
    onebox_plan_id: Optional[str] = Field(default=None, description="Onebox plan being purchased")

    # Subscription details (PRD 8.1 & 8.2) — only set for purchase_type="subscription"
    subscription_tier: Optional[str] = Field(default=None, description="Tier being purchased")
    billing_cycle: str = Field(default="monthly", description="monthly|3_months|6_months|12_months")
    credits_allocated: Optional[int] = Field(default=None, description="Total credits to be allocated for this payment")

    # Only set for purchase_type="custom_credits"
    credit_quantity: Optional[int] = Field(default=None, description="Number of bonus credits purchased (custom_credits only)")

    squad_response: Optional[dict] = Field(default=None, description="Full SQUAD webhook payload")
    created_at: datetime = Field(default_factory=datetime.utcnow)
    completed_at: Optional[datetime] = Field(default=None, description="When payment was verified")

    class Config:
        json_encoders = {ObjectId: str}
        schema_extra = {
            "example": {
                "user_id": "507f1f77bcf86cd799439011",
                "transaction_ref": "SQUAD_123456789",
                "amount": 71250,
                "currency": "NGN",
                "status": "completed",
                "payment_method": "card",
                "gateway": "squad",
                "subscription_tier": "growth",
                "billing_cycle": "3_months",
                "credits_allocated": 105
            }
        }


# ==================== CAMPAIGN TRACKING ====================
# PRD Section 9: Campaign Schema

class CampaignTracking(BaseModel):
    """
    Campaign tracking for credit usage
    PRD Section 9: Campaign Schema
    CRITICAL: Must track both retry_count AND image_retry_count separately
    """
    campaign_id: str = Field(..., description="Unique campaign identifier")
    user_id: str = Field(..., description="User who created campaign")
    credits_used: int = Field(default=1, description="Credits consumed by this campaign")
    retry_count: int = Field(default=0, description="Number of full campaign retries (PRD 3.2)")
    image_retry_count: int = Field(default=0, description="Number of image-only retries (PRD 4.2)")
    text_edit_count: int = Field(default=0, description="Text rewrites (unlimited, no cost)")
    status: Literal["pending", "completed", "failed"] = Field(default="completed", description="Campaign status")
    created_at: datetime = Field(default_factory=datetime.utcnow)

    class Config:
        json_encoders = {ObjectId: str}
        schema_extra = {
            "example": {
                "campaign_id": "507f191e810c19729de860ea",
                "user_id": "507f1f77bcf86cd799439011",
                "credits_used": 1,
                "retry_count": 0,
                "image_retry_count": 0,
                "text_edit_count": 5,
                "status": "completed"
            }
        }


# ==================== FREE TRIAL ====================
# PRD: Free Trial System V1

class UserTrial(BaseModel):
    """
    Free trial tracking per user
    PRD Section 4.1: User Trial Fields
    """
    user_id: str = Field(..., description="Reference to users collection")
    is_trial: bool = Field(default=True, description="Whether user is on trial")
    trial_start_date: datetime = Field(default_factory=datetime.utcnow, description="When trial started")
    trial_end_date: datetime = Field(..., description="When trial expires (start + 3 days)")
    trial_credits: int = Field(default=10, description="Total trial credits allocated")
    credits_remaining: int = Field(default=10, description="Trial credits remaining")
    trial_used: bool = Field(default=False, description="Whether trial has been claimed (abuse prevention)")
    created_at: datetime = Field(default_factory=datetime.utcnow)

    class Config:
        json_encoders = {ObjectId: str}
        schema_extra = {
            "example": {
                "user_id": "507f1f77bcf86cd799439011",
                "is_trial": True,
                "trial_start_date": "2026-04-13T00:00:00Z",
                "trial_end_date": "2026-04-16T00:00:00Z",
                "trial_credits": 10,
                "credits_remaining": 10,
                "trial_used": False
            }
        }


class TrialStatusResponse(BaseModel):
    """Trial status response for frontend"""
    is_trial: bool = Field(default=False)
    trial_active: bool = Field(default=False)
    trial_start_date: Optional[datetime] = None
    trial_end_date: Optional[datetime] = None
    trial_credits: int = Field(default=0)
    credits_remaining: int = Field(default=0)
    days_remaining: int = Field(default=0)
    hours_remaining: int = Field(default=0)
    trial_expired: bool = Field(default=False)
    trial_already_used: bool = Field(default=False)
    low_credit_warning: bool = Field(default=False, description="PRD 6.2: True when credits ≤ 2")


# ==================== API REQUEST/RESPONSE MODELS ====================

class InitializePaymentRequest(BaseModel):
    """
    Request to start payment flow with billing cycle and currency support
    PRD: Subscription Plan Upgrade (Multi-Duration with 5% Bulk Discount)
    Section 8.1: Billing cycle selection + Multi-currency support
    """
    tier_id: str = Field(..., description="Subscription tier to purchase")
    billing_cycle: str = Field(default="monthly", description="monthly|3_months|6_months|12_months")
    currency: str = Field(default="NGN", description="NGN or USD")
    test_amount: Optional[int] = Field(None, description="Custom test amount in NGN (only for tier_id='test')")
    test_credits: Optional[int] = Field(None, description="Custom test credits (only for tier_id='test')")

    class Config:
        schema_extra = {
            "example": {
                "tier_id": "growth",
                "billing_cycle": "3_months",
                "currency": "NGN"
            }
        }


class InitializePaymentResponse(BaseModel):
    """Response with SQUAD payment data for inline modal"""
    payment_url: str = Field(..., description="SQUAD hosted checkout page (fallback)")
    transaction_ref: str = Field(..., description="Reference for tracking")
    amount: int = Field(..., description="Payment amount in NGN")
    email: str = Field(..., description="Customer email")
    currency: str = Field(default="NGN", description="Payment currency")
    public_key: str = Field(..., description="SQUAD public key for frontend")

    class Config:
        schema_extra = {
            "example": {
                "payment_url": "https://checkout.squad.co/123456",
                "transaction_ref": "SQUAD_123456789",
                "amount": 25000,
                "email": "user@example.com",
                "currency": "NGN",
                "public_key": "pk_test_xxxxx"
            }
        }


class VerifyPaymentRequest(BaseModel):
    """Request to verify payment status"""
    transaction_ref: str = Field(..., description="SQUAD transaction reference")


class PurchaseCustomCreditsRequest(BaseModel):
    """
    Request to buy an arbitrary quantity of bonus credits at a fixed
    per-credit price (see PaymentService.CUSTOM_CREDIT_PRICE_NGN).
    Credits are added as bonus_credits (never expire) once payment verifies.
    """
    quantity: int = Field(..., ge=1, le=1000, description="Number of credits to purchase (1-1000)")
    currency: Literal["NGN", "USD"] = Field(default="NGN", description="NGN or USD")

    class Config:
        schema_extra = {
            "example": {
                "quantity": 10,
                "currency": "NGN"
            }
        }


class CreditBalanceResponse(BaseModel):
    """
    User credit balance information with billing cycle
    PRD: Subscription Plan Upgrade (Multi-Duration with 5% Bulk Discount)
    Section 8.3: Subscription Lifecycle tracking
    """
    total_credits: int
    credits_used: int
    credits_remaining: int
    subscription_tier: Optional[str] = None
    subscription_source: Optional[str] = Field(default=None, description="'access_code' if this tier is a comp grant, else None (paid)")
    billing_cycle: Optional[str] = Field(default="monthly", description="monthly|3_months|6_months|12_months")
    start_date: Optional[datetime] = Field(default=None, description="Subscription start date")
    end_date: Optional[datetime] = Field(default=None, description="Subscription end date")
    next_renewal: Optional[datetime] = None
    low_credit_warning: bool = Field(default=False, description="True if credits <= 3 (PRD 7.3)")
    has_had_plan: bool = Field(
        default=False,
        description="True if the user has ever had a plan or bought credits (beyond the free trial). Lets the app "
                    "tell 'trial ended' from 'your credits ran out' — the second must never be called a trial.",
    )
    trial_credits_included: int = Field(
        default=0,
        description="Portion of credits_remaining/total_credits coming from an unexpired trial, not the subscription/bonus wallet. Not yet populated by get_credit_balance on this branch — always 0 today, kept as a real field so admin_router.py's tier-labeling logic has something safe to read rather than erroring.",
    )

    class Config:
        schema_extra = {
            "example": {
                "total_credits": 105,
                "credits_used": 15,
                "credits_remaining": 90,
                "subscription_tier": "growth",
                "billing_cycle": "3_months",
                "start_date": "2026-04-01T00:00:00Z",
                "end_date": "2026-07-01T00:00:00Z",
                "next_renewal": "2026-07-01T00:00:00Z",
                "low_credit_warning": False
            }
        }


class SubscriptionResponse(BaseModel):
    """Current subscription details"""
    tier_id: str
    name: str
    price_ngn: int
    credits: int
    credits_remaining: int
    next_renewal: Optional[datetime] = None
    billing_cycle: str = "monthly"  # PRD 8.1: Current billing cycle

    class Config:
        schema_extra = {
            "example": {
                "tier_id": "growth",
                "name": "Growth Plan",
                "price_ngn": 25000,
                "credits": 35,
                "credits_remaining": 20,
                "next_renewal": "2026-05-06T00:00:00Z"
            }
        }


# ==================== ACCESS CODES ====================
# Admin-generated partner/comp codes — e.g. "ASA26" for the Africa SME
# Assembly partnership. Generic and reusable: any admin can create a new
# code at any time, for any plan, any duration, handed to anybody. Each
# redeemer gets their own access window starting from THEIR redemption
# date, not a shared expiry tied to the code itself.

class AccessCode(BaseModel):
    code: str = Field(..., description="Normalized uppercase, e.g. 'ASA26'")
    plan_tier_id: str = Field(..., description="subscription_tiers.tier_id to grant, e.g. 'starter'")
    duration_days: int = Field(..., description="How many days of access from each user's own redemption date")
    max_redemptions: Optional[int] = Field(default=None, description="None = unlimited redemptions")
    redemption_count: int = Field(default=0, description="How many times this code has been redeemed so far")
    is_active: bool = Field(default=True, description="Admin can deactivate a code early without deleting it")
    expires_at: Optional[datetime] = Field(default=None, description="Code's own redeem-by deadline; None = open-ended")
    label: str = Field(default="", description="Human-readable note, e.g. 'Africa SME Assembly partnership'")
    # Two distinct modes, both real: a SHARED/open code (assigned_emails=[])
    # is handed to a firm and anyone who has it can redeem it, up to
    # max_redemptions times. An ASSIGNED code is reserved for a specific
    # roster of people from creation — visible as "who this is for" in the
    # admin panel immediately, not just discoverable after they redeem — and
    # enforced at redemption time (see billing_router.py's redeem_access_code):
    # only an email on this list can ever successfully redeem it, checked
    # against the redeeming account's own email, not first-come-first-served.
    # Normalized lowercase; matching is case-insensitive. One person = a
    # list of one; this is what makes a 20-person partner rollout the same
    # code, not 20 separate codes.
    assigned_emails: List[str] = Field(
        default_factory=list,
        description="If non-empty, ONLY these emails can redeem this code — a roster of personal invites, not a shared code",
    )
    created_by: str = Field(..., description="Admin email who created this code")
    created_at: datetime = Field(default_factory=datetime.utcnow)

    class Config:
        schema_extra = {
            "example": {
                "code": "ASA26",
                "plan_tier_id": "starter",
                "duration_days": 60,
                "max_redemptions": None,
                "redemption_count": 3,
                "is_active": True,
                "expires_at": None,
                "label": "Africa SME Assembly partnership",
                "created_by": "admin@urisocial.com",
            }
        }


class AccessCodeRedemption(BaseModel):
    code: str
    user_id: str = Field(..., description="The billing id (users.userId) that redeemed this code")
    plan_tier_id: str = Field(..., description="Snapshot of the plan granted — survives a later edit to the code")
    access_start: datetime
    access_end: datetime
    previous_subscription_tier: Optional[str] = Field(
        default=None, description="What the user had before redeeming, for support/audit visibility"
    )
    redeemed_at: datetime = Field(default_factory=datetime.utcnow)
    # Set the moment CreditService.deduct_credit sees this grant's credits
    # hit 0 — a comp grant ends whichever comes first: end_date, or running
    # out of credits. None while access is still live (whether still active
    # or naturally lapsed by end_date via the daily expiry sweep, which
    # doesn't touch these two fields — only genuine early exhaustion does).
    revoked_at: Optional[datetime] = None
    revocation_reason: Optional[str] = Field(default=None, description="e.g. 'credits_exhausted'")


class RedeemAccessCodeRequest(BaseModel):
    code: str = Field(..., min_length=1, description="The code to redeem, case-insensitive")


class CreateAccessCodeRequest(BaseModel):
    code: Optional[str] = Field(default=None, description="Omit to auto-generate a random code")
    plan_tier_id: str
    duration_days: int = Field(..., gt=0)
    max_redemptions: Optional[int] = Field(default=None, gt=0)
    expires_at: Optional[datetime] = None
    label: str = ""
    assigned_emails: Optional[List[str]] = Field(
        default=None, description="Reserve this code for these specific people — omit/empty for a shared code anyone can redeem"
    )
    send_email: bool = Field(
        default=True, description="If assigned_emails is set, email each of them the code immediately after creation"
    )


class UpdateAccessCodeRequest(BaseModel):
    is_active: Optional[bool] = None
    label: Optional[str] = None
    assigned_emails: Optional[List[str]] = Field(
        default=None, description="Replaces the whole roster — pass [] to clear an existing assignment entirely"
    )
