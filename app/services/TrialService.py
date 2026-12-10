"""
Free Trial Service
Aligned with Free Trial PRD V1

Handles:
- Trial activation on signup (PRD 5.1)
- Trial status checks (PRD 5.3)
- Trial credit deduction (PRD 5.2)
- Trial expiry logic (PRD 2.3)
- Abuse prevention (PRD 8)
- Wallet creation on trial expiry
"""
from typing import Optional
from datetime import datetime, timedelta
from math import ceil
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument
from app.database import get_db
from app.domain.models.billing_models import (
    UserTrial,
    TrialStatusResponse,
    CreditTransaction,
    UserCreditWallet,
)

# Trial configuration constants (PRD Section 2)
TRIAL_DURATION_DAYS = 7  # Extended from 3 to 7 days
TRIAL_CREDITS = 10
LOW_CREDIT_THRESHOLD = 2  # PRD 6.2: Warning when credits ≤ 2


class TrialService:
    """
    Free trial lifecycle management
    PRD Sections 2-8: Trial activation, usage, expiry, and abuse prevention
    """

    def __init__(self):
        self._db: Optional[AsyncIOMotorDatabase] = None

    @property
    def db(self) -> AsyncIOMotorDatabase:
        # Never cache the live handle beyond this call — see CreditService.db
        # for why: a cached reference here survives a DocumentDB password
        # rotation with the dead old password baked in, which took prod down.
        # _db only ever holds a value in tests, which inject a substitute.
        return self._db if self._db is not None else get_db()

    @property
    def trials_collection(self):
        return self.db["user_trials"]

    @property
    def credit_transactions_collection(self):
        return self.db["credit_transactions"]

    @property
    def user_credits_collection(self):
        return self.db["user_credits"]

    async def _ensure_wallet_on_trial_expiry(self, user_id: str) -> None:
        """
        Create a credit wallet with 0 credits when trial expires.
        This ensures users without subscriptions are properly blocked.
        """
        existing_wallet = await self.user_credits_collection.find_one({"user_id": user_id})
        if existing_wallet:
            return  # User already has a wallet, no need to create

        now = datetime.utcnow()
        wallet = UserCreditWallet(
            user_id=user_id,
            bonus_credits=0,
            subscription_credits=0,
            total_credits=0,
            credits_used=0,
            credits_remaining=0,
            subscription_tier=None,
            next_renewal=None,
            created_at=now,
            updated_at=now
        )

        await self.user_credits_collection.insert_one(wallet.dict(exclude_none=True))
        print(f"[TrialService] Created 0-credit wallet for user {user_id} after trial expiry")

    # ==================== PRD 5.1: Trial Activation ====================

    async def activate_trial(self, user_id: str) -> TrialStatusResponse:
        """
        Activate free trial for a new user.
        PRD 5.1: On successful signup, assign trial.

        Abuse prevention (PRD 8): One trial per user_id.
        """
        # Check if user already had a trial
        existing = await self.trials_collection.find_one({"user_id": user_id})
        if existing:
            # PRD 8: One trial per user — return current status
            return await self.get_trial_status(user_id)

        now = datetime.utcnow()
        trial = UserTrial(
            user_id=user_id,
            is_trial=True,
            trial_start_date=now,
            trial_end_date=now + timedelta(days=TRIAL_DURATION_DAYS),
            trial_credits=TRIAL_CREDITS,
            credits_remaining=TRIAL_CREDITS,
            trial_used=True,
            created_at=now,
        )

        await self.trials_collection.insert_one(trial.dict(exclude_none=True))

        # Log the trial credit allocation
        await self.credit_transactions_collection.insert_one(
            CreditTransaction(
                user_id=user_id,
                type="trial",
                amount=TRIAL_CREDITS,
                balance_before=0,
                balance_after=TRIAL_CREDITS,
                reason="trial",
                created_at=now,
            ).dict(exclude_none=True)
        )

        return await self._build_status(trial.dict())

    # ==================== PRD 5.3: Expiry Check ====================

    async def get_trial_status(self, user_id: str) -> TrialStatusResponse:
        """
        Get current trial status.
        PRD 5.3: Run check on login, content generation, cron.
        PRD 4.2: trial_active = current_time < trial_end_date AND credits_remaining > 0
        """
        trial_doc = await self.trials_collection.find_one({"user_id": user_id})

        if not trial_doc:
            return TrialStatusResponse(
                is_trial=False,
                trial_active=False,
                trial_expired=False,
                trial_already_used=False,
            )

        # Subscribed during the trial before the trial was closed on subscribing
        # (see take_trial_credits_for_subscription): the leftover credits are
        # already in the wallet, so the trial is closed now. Without this they
        # were counted twice ("20 plan + 10 trial" showed 40, not 30).
        if not trial_doc.get("converted_to_subscription") and trial_doc.get("credits_remaining", 0) > 0:
            if await self._subscribed_during_trial(user_id, trial_doc):
                trial_doc = await self.trials_collection.find_one_and_update(
                    {"user_id": user_id},
                    {"$set": {"credits_remaining": 0, "converted_to_subscription": True,
                              "converted_at": datetime.utcnow()}},
                    return_document=ReturnDocument.AFTER,
                ) or trial_doc

        return await self._build_status(trial_doc)

    async def _subscribed_during_trial(self, user_id: str, trial_doc: dict) -> bool:
        """Whether a subscription began while this trial was running. The old
        subscribe code always carried the trial's unused credits into the wallet
        in exactly that case (its record of doing so failed to save, so the
        wallet's start date is what tells)."""
        wallet = await self.db["user_credits"].find_one(
            {"user_id": user_id}, {"subscription_tier": 1, "start_date": 1})
        started = (wallet or {}).get("start_date")
        if not (wallet and wallet.get("subscription_tier") and started):
            return False
        begin, end = trial_doc.get("trial_start_date"), trial_doc.get("trial_end_date")
        return bool(begin and end and begin <= started <= end)

    async def take_trial_credits_for_subscription(self, user_id: str) -> int:
        """On subscribing: take the trial's unused credits off the trial (they move
        to the wallet as bonus credits) and close the trial, in one atomic step, so
        they can never be counted twice and two payment confirmations racing can't
        both carry them over. Returns how many credits were taken."""
        now = datetime.utcnow()
        before = await self.trials_collection.find_one_and_update(
            {"user_id": user_id, "trial_end_date": {"$gt": now}, "credits_remaining": {"$gt": 0},
             "converted_to_subscription": {"$ne": True}},
            {"$set": {"credits_remaining": 0, "converted_to_subscription": True, "converted_at": now}},
            return_document=ReturnDocument.BEFORE,
        )
        return int(before.get("credits_remaining", 0)) if before else 0

    async def _build_status(self, trial_doc: dict) -> TrialStatusResponse:
        """Build TrialStatusResponse from a trial document."""
        now = datetime.utcnow()
        end_date = trial_doc["trial_end_date"]
        credits_remaining = trial_doc["credits_remaining"]

        # PRD 4.2: trial_active = current_time < trial_end_date AND credits_remaining > 0.
        # Deliberately NOT subscription-aware — the trial keeps running on its
        # own clock regardless of subscription status; it isn't cut short just
        # because the user subscribed. Combining trial + subscription credits
        # into one displayed balance, and suppressing "upgrade" messaging for
        # subscribers, both belong in the credit-balance/display layer, not
        # here — see CreditService.get_credit_balance.
        time_remaining = end_date - now
        is_active = now < end_date and credits_remaining > 0

        total_seconds_remaining = max(0, time_remaining.total_seconds())
        days_remaining = ceil(total_seconds_remaining / 86400) if total_seconds_remaining > 0 else 0
        hours_remaining = max(0, int(time_remaining.total_seconds() // 3600))
        # A trial that became a subscription didn't "expire": no trial-ended messaging.
        trial_expired = (not is_active and trial_doc.get("trial_used", False)
                         and not trial_doc.get("converted_to_subscription"))

        return TrialStatusResponse(
            is_trial=trial_doc.get("is_trial", False),
            trial_active=is_active,
            trial_start_date=trial_doc.get("trial_start_date"),
            trial_end_date=end_date,
            trial_credits=trial_doc.get("trial_credits", TRIAL_CREDITS),
            credits_remaining=credits_remaining,
            days_remaining=days_remaining,
            hours_remaining=hours_remaining,
            trial_expired=trial_expired,
            trial_already_used=trial_doc.get("trial_used", False),
            low_credit_warning=credits_remaining <= LOW_CREDIT_THRESHOLD and credits_remaining > 0,
        )

    # ==================== PRD 5.2: Credit Deduction ====================

    async def deduct_trial_credit(
        self,
        user_id: str,
        campaign_id: str,
        reason: str = "campaign_generation",
        amount: int = 1,  # NEW: Support deducting multiple credits (for carousel)
    ) -> bool:
        """
        Deduct N trial credits (default 1).
        PRD 5.2: Works same as paid users — deduct 1 credit per campaign.
        For carousels: deduct 1 credit per image.
        Returns False if trial expired or insufficient credits.
        """
        now = datetime.utcnow()

        # Atomic check-and-decrement: the expiry/balance guard lives in the
        # filter, so two concurrent requests can't both read the same
        # credits_remaining and both succeed (the old find_one -> $set
        # pattern allowed exactly that).
        updated = await self.trials_collection.find_one_and_update(
            {
                "user_id": user_id,
                "trial_end_date": {"$gt": now},
                "credits_remaining": {"$gte": amount},
            },
            {"$inc": {"credits_remaining": -amount}},
            return_document=ReturnDocument.AFTER,
        )

        if not updated:
            return False

        balance_after = updated["credits_remaining"]
        balance_before = balance_after + amount

        # Log deduction
        await self.credit_transactions_collection.insert_one(
            CreditTransaction(
                user_id=user_id,
                type="deduction",
                amount=-amount,  # Log actual amount deducted
                balance_before=balance_before,
                balance_after=balance_after,
                reason=reason,
                campaign_id=campaign_id,
                wallet="trial",
                created_at=now,
            ).dict(exclude_none=True)
        )

        from app.services.CreditService import notify_balance_crossing
        await notify_balance_crossing(lambda: self.db, user_id, balance_before, balance_after,
                                      monthly_credits=TRIAL_CREDITS)
        return True

    async def refund_trial_credit(
        self,
        user_id: str,
        campaign_id: str,
        reason: str = "refund",
        amount: int = 1,
        notes: Optional[str] = None,
    ) -> bool:
        """
        Refund N trial credits back to the user's trial balance (for jobs that
        failed because of a system error after credits were already deducted).
        Not gated on trial_end_date — a job that finishes processing after the
        trial window closed should still return its credits.
        """
        now = datetime.utcnow()
        updated = await self.trials_collection.find_one_and_update(
            {"user_id": user_id},
            {"$inc": {"credits_remaining": amount}},
            return_document=ReturnDocument.AFTER,
        )
        if not updated:
            return False

        balance_after = updated["credits_remaining"]
        balance_before = balance_after - amount

        await self.credit_transactions_collection.insert_one(
            CreditTransaction(
                user_id=user_id,
                type="refund",
                amount=amount,
                balance_before=balance_before,
                balance_after=balance_after,
                reason=reason,
                campaign_id=campaign_id,
                notes=notes,
                wallet="trial",
                created_at=now,
            ).dict(exclude_none=True)
        )
        return True

    # ==================== PRD 5.3 & 5.4: Access Control ====================

    async def can_generate(self, user_id: str) -> bool:
        """
        Check if trial user can generate content.
        PRD 5.4: If trial inactive → block content generation.
        Creates wallet with 0 credits if trial expired.
        """
        trial_doc = await self.trials_collection.find_one({"user_id": user_id})
        if not trial_doc:
            return False

        now = datetime.utcnow()
        is_active = now < trial_doc["trial_end_date"] and trial_doc["credits_remaining"] > 0

        # If trial expired, ensure wallet exists with 0 credits
        if not is_active:
            await self._ensure_wallet_on_trial_expiry(user_id)

        return is_active

    async def has_active_trial(self, user_id: str) -> bool:
        """
        Check if user has an active trial (not expired, has credits).
        Creates wallet with 0 credits if trial expired.
        """
        return await self.can_generate(user_id)

    async def has_used_trial(self, user_id: str) -> bool:
        """PRD 8: Check if user has already used their trial (abuse prevention)."""
        trial_doc = await self.trials_collection.find_one({"user_id": user_id})
        return trial_doc is not None

    async def admin_adjust_trial_credits(
        self, user_id: str, amount: int, notes: Optional[str] = None
    ) -> TrialStatusResponse:
        """
        Signed delta to a trial's credits_remaining, floored at 0. Logs a
        credit_transactions entry with type="admin_adjustment" — the auditable,
        in-app replacement for editing user_trials by hand in Mongo.
        """
        trial_doc = await self.trials_collection.find_one({"user_id": user_id})
        if not trial_doc:
            raise ValueError(f"No trial found for user {user_id}")

        now = datetime.utcnow()
        current = trial_doc["credits_remaining"]
        new_remaining = max(0, current + amount)
        applied_amount = new_remaining - current  # what actually changed, after flooring

        updated = await self.trials_collection.find_one_and_update(
            {"user_id": user_id},
            {"$set": {"credits_remaining": new_remaining}},
            return_document=ReturnDocument.AFTER,
        )

        await self.credit_transactions_collection.insert_one(
            CreditTransaction(
                user_id=user_id,
                type="admin_adjustment",
                amount=applied_amount,
                balance_before=current,
                balance_after=new_remaining,
                reason="admin_adjustment",
                notes=notes,
                created_at=now,
            ).dict(exclude_none=True)
        )

        if new_remaining == 0:
            await self._ensure_wallet_on_trial_expiry(user_id)

        return await self._build_status(updated)

    async def admin_expire_trial(self, user_id: str, notes: Optional[str] = None) -> TrialStatusResponse:
        """
        Force-expire a trial: credits_remaining=0, trial_used=True. The exact
        manual edit that used to require a raw Mongo write, now a named,
        logged code path.
        """
        trial_doc = await self.trials_collection.find_one({"user_id": user_id})
        if not trial_doc:
            raise ValueError(f"No trial found for user {user_id}")

        now = datetime.utcnow()
        current = trial_doc["credits_remaining"]

        updated = await self.trials_collection.find_one_and_update(
            {"user_id": user_id},
            {"$set": {"credits_remaining": 0, "trial_used": True}},
            return_document=ReturnDocument.AFTER,
        )

        if current != 0:
            await self.credit_transactions_collection.insert_one(
                CreditTransaction(
                    user_id=user_id,
                    type="admin_adjustment",
                    amount=-current,
                    balance_before=current,
                    balance_after=0,
                    reason="admin_adjustment",
                    notes=notes or "Trial force-expired by admin",
                    created_at=now,
                ).dict(exclude_none=True)
            )

        await self._ensure_wallet_on_trial_expiry(user_id)

        return await self._build_status(updated)


# Module-level singleton
trial_service = TrialService()
