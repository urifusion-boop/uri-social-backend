"""
Credit Management Service
Strictly aligned with PRICING PRD V1

Handles all credit operations:
- Balance checking (PRD 7.1)
- Credit deduction (PRD 7.2)
- Credit allocation (PRD 6.3)
- Low credit warnings (PRD 7.3)
- Transaction logging (PRD 11)
"""
from typing import Optional, List, Dict
from datetime import datetime, timedelta
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReadPreference, ReturnDocument
from app.database import get_db
from app.domain.models.billing_models import (
    UserCreditWallet,
    CreditTransaction,
    CreditBalanceResponse
)


def carousel_credit_cost(drafts: Optional[List[Dict]], requested_slides: int) -> int:
    """Credits for a carousel: 1 per slide image, however many platforms it's made for.

    A 3-slide carousel is 3 credits whether it's generated for 1 platform or 4 (the
    rule the pre-generation credit check and the content calendar already use). The
    drafts list holds one draft per platform, each with the same slides, so the count
    comes from the slides actually generated, falling back to what was requested.
    """
    slide_counts = [len(d.get("slides") or []) for d in (drafts or []) if isinstance(d, dict)]
    slides = max(slide_counts) if slide_counts else 0
    return max(1, slides or requested_slides or 1)


class CreditService:
    """
    Credit balance and transaction management
    PRD Sections 7 & 11: Credit Balance System & System Limits
    """

    def __init__(self):
        self._db: Optional[AsyncIOMotorDatabase] = None

    @property
    def db(self) -> AsyncIOMotorDatabase:
        # Never cache the live handle beyond this call: get_db() is a cheap,
        # no-I/O lookup of whatever database.client currently is, and caching
        # it here is exactly what caused a prod outage — a DocumentDB
        # password rotation swaps that module-level client, but a singleton
        # that squirreled away its own reference kept authenticating with
        # the dead one until the whole process restarted. _db only ever
        # holds a value in tests, which inject a substitute directly.
        return self._db if self._db is not None else get_db()

    @property
    def user_credits_collection(self):
        return self.db["user_credits"]

    @property
    def credit_transactions_collection(self):
        return self.db["credit_transactions"]

    # ==================== PRD 7.1: User Wallet ====================

    async def get_user_wallet(self, user_id: str) -> Optional[UserCreditWallet]:
        """
        Get user credit wallet
        Returns None if user has no wallet (never subscribed)

        Read from the primary: prod reads from replicas by default (secondaryPreferred), and a
        balance is read straight after it's written (grant a plan, spend a credit). A replica
        that hadn't caught up returned no wallet at all for a user whose first wallet had just
        been created, and the admin "Assign plan" crashed on it (prod 2026-11-16).
        """
        wallet_doc = await _primary(self.user_credits_collection).find_one({"user_id": user_id})
        if not wallet_doc:
            return None

        wallet_doc["_id"] = str(wallet_doc["_id"])

        # Recalculate total_credits and credits_remaining from source fields
        # This ensures correct values even if database has stale computed fields
        # NOTE: subscription_credits and bonus_credits already have deductions applied,
        # so credits_remaining = bonus_credits + subscription_credits (no need to subtract credits_used)
        bonus_credits = wallet_doc.get("bonus_credits", 0)
        subscription_credits = wallet_doc.get("subscription_credits", 0)

        wallet_doc["total_credits"] = bonus_credits + subscription_credits
        wallet_doc["credits_remaining"] = bonus_credits + subscription_credits

        return UserCreditWallet(**wallet_doc)

    async def get_credit_balance(self, user_id: str) -> CreditBalanceResponse:
        """
        Get user credit balance with low credit warning
        PRD 7.3: Low Credit Warning when credits ≤ 3

        Includes any still-unexpired trial credits in the total — a trial
        isn't cut short by subscribing, it keeps counting down on its own
        clock, and the credits it still has should be usable alongside the
        subscription balance until it naturally runs out (date passes or its
        own credits hit 0). Confirmed live: a starter subscriber with 20 real
        credits and 10 unexpired trial credits was shown only "10 credits" —
        the wallet-only number — instead of the combined 30 they actually had.
        """
        wallet = await self.get_user_wallet(user_id)

        # Trial contribution is independent of whether a wallet/subscription
        # exists at all — imported here (not at module level) to avoid a
        # CreditService <-> TrialService import-order dependency at startup.
        from app.services.TrialService import trial_service
        trial_status = await trial_service.get_trial_status(user_id)
        trial_credits_included = trial_status.credits_remaining if trial_status.trial_active else 0

        if not wallet:
            # No subscription/bonus wallet — balance is whatever unexpired trial credits remain
            return CreditBalanceResponse(
                total_credits=trial_credits_included,
                credits_used=0,
                credits_remaining=trial_credits_included,
                subscription_tier=None,
                subscription_source=None,
                start_date=None,
                end_date=None,
                next_renewal=None,
                low_credit_warning=trial_credits_included == 0,
                trial_credits_included=trial_credits_included,
            )

        total_remaining = wallet.credits_remaining + trial_credits_included

        # PRD 7.3: Trigger warning when credits ≤ 3
        low_credit_warning = total_remaining <= 3

        return CreditBalanceResponse(
            has_had_plan=bool(wallet.subscription_tier) or await self.has_had_plan(user_id),
            total_credits=wallet.total_credits,
            credits_used=wallet.credits_used,
            credits_remaining=total_remaining,
            subscription_tier=wallet.subscription_tier,
            subscription_source=wallet.subscription_source,
            start_date=wallet.start_date,
            end_date=wallet.end_date,
            next_renewal=wallet.next_renewal,
            low_credit_warning=low_credit_warning,
            trial_credits_included=trial_credits_included
        )

    async def has_had_plan(self, user_id: str) -> bool:
        """Has this user ever had a plan or bought credits — a subscription,
        a credit purchase or bonus, or a redeemed access code? A trial alone
        doesn't count. (An access-code plan ends when its credits run out, so
        the wallet's current tier alone can't answer this.)"""
        if await self.credit_transactions_collection.find_one(
            {"user_id": user_id, "type": {"$in": ["allocation", "bonus"]}}, {"_id": 1}
        ):
            return True
        return bool(await self.db["access_code_redemptions"].find_one({"user_id": user_id}, {"_id": 1}))

    async def create_wallet(
        self,
        user_id: str,
        total_credits: int,
        subscription_tier: str
    ) -> UserCreditWallet:
        """
        Create initial credit wallet for new subscriber
        """
        wallet = UserCreditWallet(
            user_id=user_id,
            bonus_credits=0,
            subscription_credits=total_credits,
            frozen_credits=0,
            total_credits=total_credits,
            credits_used=0,
            credits_remaining=total_credits,
            subscription_tier=subscription_tier,
            next_renewal=datetime.utcnow() + timedelta(days=30),  # Monthly billing
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow()
        )

        await self.user_credits_collection.insert_one(wallet.dict(exclude_none=True))
        return wallet

    async def add_bonus_credits(
        self,
        user_id: str,
        bonus_amount: int,
        reason: str = "bonus"
    ) -> UserCreditWallet:
        """
        Add bonus credits to user wallet
        Bonus credits are consumed first and never expire
        """
        wallet = await self.get_user_wallet(user_id)

        if not wallet:
            # Create wallet with bonus credits only
            new_wallet = UserCreditWallet(
                user_id=user_id,
                bonus_credits=bonus_amount,
                subscription_credits=0,
                frozen_credits=0,
                total_credits=bonus_amount,
                credits_used=0,
                credits_remaining=bonus_amount,
                subscription_tier=None,
                next_renewal=None,
                created_at=datetime.utcnow(),
                updated_at=datetime.utcnow()
            )
            await self.user_credits_collection.insert_one(new_wallet.dict(exclude_none=True))

            # Log bonus transaction
            await self.credit_transactions_collection.insert_one(
                CreditTransaction(
                    user_id=user_id,
                    type="bonus",
                    amount=bonus_amount,
                    balance_before=0,
                    balance_after=bonus_amount,
                    reason=reason,
                    created_at=datetime.utcnow()
                ).dict(exclude_none=True)
            )

            return new_wallet

        # Add to existing wallet
        current_bonus = getattr(wallet, 'bonus_credits', 0)
        new_bonus = current_bonus + bonus_amount
        new_total = new_bonus + getattr(wallet, 'subscription_credits', 0)
        new_remaining = new_total - wallet.credits_used

        await self.user_credits_collection.update_one(
            {"user_id": user_id},
            {
                "$set": {
                    "bonus_credits": new_bonus,
                    "total_credits": new_total,
                    "credits_remaining": new_remaining,
                    "updated_at": datetime.utcnow()
                }
            }
        )

        # Log bonus transaction
        await self.credit_transactions_collection.insert_one(
            CreditTransaction(
                user_id=user_id,
                type="bonus",
                amount=bonus_amount,
                balance_before=wallet.credits_remaining,
                balance_after=new_remaining,
                reason=reason,
                created_at=datetime.utcnow()
            ).dict(exclude_none=True)
        )

        wallet.bonus_credits = new_bonus
        wallet.total_credits = new_total
        wallet.credits_remaining = new_remaining
        return wallet

    async def admin_adjust_credits(self, user_id: str, amount: int, notes: Optional[str] = None) -> UserCreditWallet:
        """
        Signed delta to bonus_credits, floored at 0 — never negative (an admin
        correcting an over-grant reduces to zero, not into debt). Logs a real
        credit_transactions entry with type="admin_adjustment" so this is
        auditable exactly like every other balance change, unlike a raw DB edit.
        Distinct from add_bonus_credits (always-positive, reason from a fixed
        set) — this accepts a signed amount and a free-text admin note.
        """
        wallet = await self.get_user_wallet(user_id)

        if not wallet:
            new_bonus = max(0, amount)
            new_wallet = UserCreditWallet(
                user_id=user_id,
                bonus_credits=new_bonus,
                subscription_credits=0,
                frozen_credits=0,
                total_credits=new_bonus,
                credits_used=0,
                credits_remaining=new_bonus,
                subscription_tier=None,
                next_renewal=None,
                created_at=datetime.utcnow(),
                updated_at=datetime.utcnow()
            )
            await self.user_credits_collection.insert_one(new_wallet.dict(exclude_none=True))

            await self.credit_transactions_collection.insert_one(
                CreditTransaction(
                    user_id=user_id,
                    type="admin_adjustment",
                    amount=new_bonus,  # actual amount applied, may differ from `amount` if floored
                    balance_before=0,
                    balance_after=new_bonus,
                    reason="admin_adjustment",
                    notes=notes,
                    created_at=datetime.utcnow()
                ).dict(exclude_none=True)
            )
            return new_wallet

        current_bonus = getattr(wallet, 'bonus_credits', 0)
        new_bonus = max(0, current_bonus + amount)
        new_total = new_bonus + getattr(wallet, 'subscription_credits', 0)
        # bonus_credits/subscription_credits are already net of usage (see
        # get_user_wallet()'s own recompute, which never subtracts
        # credits_used again) — subtracting it here double-counted every
        # credit the user had ever used, so a grant meant to bring someone
        # back to e.g. 20 credits could write a negative credits_remaining
        # once their lifetime credits_used passed the grant amount.
        new_remaining = new_total
        applied_amount = new_bonus - current_bonus  # what actually changed, after flooring

        await self.user_credits_collection.update_one(
            {"user_id": user_id},
            {
                "$set": {
                    "bonus_credits": new_bonus,
                    "total_credits": new_total,
                    "credits_remaining": new_remaining,
                    "updated_at": datetime.utcnow()
                }
            }
        )

        await self.credit_transactions_collection.insert_one(
            CreditTransaction(
                user_id=user_id,
                type="admin_adjustment",
                amount=applied_amount,
                balance_before=wallet.credits_remaining,
                balance_after=new_remaining,
                reason="admin_adjustment",
                notes=notes,
                created_at=datetime.utcnow()
            ).dict(exclude_none=True)
        )

        wallet.bonus_credits = new_bonus
        wallet.total_credits = new_total
        wallet.credits_remaining = new_remaining
        return wallet

    # ==================== PRD 7.2: Deduction Logic ====================

    async def check_sufficient_credits(self, user_id: str, required: int = 1) -> bool:
        """
        Check if user has sufficient credits
        PRD 7.2: if credits_remaining >= 1: allow, else: block action

        Users without wallet are blocked (must have trial or subscription)
        """
        wallet = await self.get_user_wallet(user_id)

        if not wallet:
            # No wallet = never subscribed = blocked
            return False

        return wallet.credits_remaining >= required

    async def deduct_credit(
        self,
        user_id: str,
        campaign_id: str,
        reason: str = "campaign_generation",
        retry_count: int = 0,
        amount: int = 1  # NEW: Support deducting multiple credits (for carousel)
    ) -> bool:
        """
        Deduct N credits from user balance (default 1)
        PRD 7.2: Deduction Logic
        PRD 11: Must log all credit usage events

        Credit deduction priority:
        1. Subscription credits (consumed first - they expire monthly)
        2. Bonus credits (consumed second - they never expire)

        This ensures subscription credits are used before expiry.

        Legacy users (without wallet) are not deducted - backward compatibility

        Args:
            amount: Number of credits to deduct (default=1, for carousel can be N slides)

        Returns:
            bool: True if deduction successful, False if insufficient credits
        """
        # Cheap existence check only — decides the legacy-bypass branch. The
        # actual balance guard below is atomic, so this read can go stale
        # without opening a double-spend window.
        wallet_exists = await self.user_credits_collection.find_one(
            {"user_id": user_id}, {"_id": 1}
        )
        if not wallet_exists:
            # Legacy user from before billing system - skip deduction
            return True

        # Deduct from subscription first (use before expiry), then bonus
        # (never expires). This used to be a single atomic update-pipeline
        # operation (array-form find_one_and_update) — correct, but DocumentDB
        # only supports update pipelines on 5.0+, and both our dev and prod
        # clusters are older: every deduction failed with "Failed to parse
        # update: field must be of BSON type object" (DocumentDB rejecting the
        # pipeline array). Replaced with a compare-and-swap retry loop using
        # plain update operators, which every DocumentDB version supports:
        # read the balance, compute the new one, then write it back with a
        # filter matching the exact values just read. A concurrent deduction
        # that changes the balance in between makes the write match zero
        # documents, so we retry with a fresh read instead of both requests
        # silently double-spending off the same stale balance.
        max_attempts = 8
        updated = None
        for _attempt in range(max_attempts):
            wallet = await self.user_credits_collection.find_one(
                {"user_id": user_id},
                {"subscription_credits": 1, "bonus_credits": 1, "credits_used": 1},
            )
            if not wallet:
                return False

            sub_before = wallet.get("subscription_credits") or 0
            bonus_before = wallet.get("bonus_credits") or 0
            credits_used_before = wallet.get("credits_used") or 0

            if sub_before + bonus_before < amount:
                return False

            deduct_from_subscription = min(sub_before, amount)
            deduct_from_bonus = amount - deduct_from_subscription
            sub_after = sub_before - deduct_from_subscription
            bonus_after = bonus_before - deduct_from_bonus
            credits_remaining_after = sub_after + bonus_after

            # Match the exact balance just read — for a legacy document where
            # the field is missing entirely (not just zero), $in: [None, ...]
            # matches both "missing" and "explicitly null" the way Mongo
            # query semantics already treat those as equivalent, so a legacy
            # doc that's still unmigrated by the time we write doesn't spin
            # forever failing to match its own read.
            match_filter = {
                "user_id": user_id,
                "subscription_credits": (
                    sub_before if wallet.get("subscription_credits") is not None
                    else {"$in": [None, sub_before]}
                ),
                "bonus_credits": (
                    bonus_before if wallet.get("bonus_credits") is not None
                    else {"$in": [None, bonus_before]}
                ),
            }

            updated = await self.user_credits_collection.find_one_and_update(
                match_filter,
                {
                    "$set": {
                        "subscription_credits": sub_after,
                        "bonus_credits": bonus_after,
                        "credits_used": credits_used_before + amount,
                        "total_credits": credits_remaining_after,
                        "credits_remaining": credits_remaining_after,
                        "updated_at": datetime.utcnow(),
                    }
                },
                return_document=ReturnDocument.AFTER,
            )
            if updated:
                break

        if not updated:
            # Either the wallet vanished, the balance guard failed (both mean
            # "insufficient credits" now), or we lost every CAS race under
            # contention after max_attempts retries — safer to fail the
            # deduction than guess at a stale balance.
            return False

        balance_after = updated["credits_remaining"]
        balance_before = balance_after + amount

        # PRD 11: Log all credit usage events
        transaction = CreditTransaction(
            user_id=user_id,
            type="deduction",
            amount=-amount,  # Log actual amount deducted
            balance_before=balance_before,
            balance_after=balance_after,
            reason=reason,
            campaign_id=campaign_id,
            retry_count=retry_count,
            wallet="paid",
            created_at=datetime.utcnow()
        )

        await self.credit_transactions_collection.insert_one(
            transaction.dict(exclude_none=True)
        )

        if balance_after <= 0 and updated.get("subscription_source") == "access_code" and updated.get("subscription_tier"):
            await self._revoke_comp_grant(user_id, reason="credits_exhausted")

        await notify_balance_crossing(lambda: self.db, user_id, balance_before, balance_after,
                                      monthly_credits=monthly_credits_for(updated.get("subscription_tier")))
        return True

    async def _revoke_comp_grant(self, user_id: str, reason: str, code: Optional[str] = None) -> bool:
        """
        A comp grant (redeemed access code) ends whichever comes first:
        end_date, or running out of credits — it never refills mid-window
        the way a real paid subscription does (that's the whole point of
        subscription_source='access_code': it was granted once, deliberately
        not on a renewal cycle). This clears the wallet and marks the
        redemption record for auditability so an admin looking at Access
        Codes sees WHY access ended, not just that it did.

        If `code` is given, only acts when THAT code is the one currently in
        effect for this user (an admin revoking one specific code must never
        clobber a different, unrelated grant the user has since moved to);
        otherwise targets whichever redemption is currently the active,
        unrevoked one for this user (the "ran out of credits" path, where
        there's exactly one such grant by construction — see
        redeem_access_code's no-stacking guard).

        Returns whether a grant was actually revoked.
        """
        wallet = await self.user_credits_collection.find_one({"user_id": user_id})
        if not wallet or wallet.get("subscription_source") != "access_code":
            return False

        # Most recent unrevoked redemption specifically — a user could have
        # redeemed an earlier code that already lapsed by end_date (which
        # never sets revoked_at, only an explicit revoke does), so a bare
        # "revoked_at: None" match without picking the newest one could hit
        # a stale record instead of the grant actually in effect.
        query = {"user_id": user_id, "revoked_at": None}
        if code:
            query["code"] = code
        current = await self.db["access_code_redemptions"].find_one(query, sort=[("redeemed_at", -1)])
        if not current:
            return False
        if code and wallet.get("subscription_tier") != current.get("plan_tier_id"):
            # The wallet's current tier no longer matches this redemption —
            # it's been superseded by something else; nothing to revoke here.
            return False

        await self.user_credits_collection.update_one(
            {"user_id": user_id},
            {"$set": {
                "subscription_tier": None,
                "subscription_credits": 0,
                "subscription_source": None,
                "start_date": None,
                "end_date": None,
                "updated_at": datetime.utcnow(),
            }},
        )
        await self.db["access_code_redemptions"].update_one(
            {"user_id": user_id, "code": current["code"], "redeemed_at": current["redeemed_at"]},
            {"$set": {"revoked_at": datetime.utcnow(), "revocation_reason": reason}},
        )
        return True

    async def revoke_comp_grants_for_code(self, code: str) -> List[str]:
        """
        Called when an admin revokes a code (is_active -> False): unlike
        letting it just lapse (which only stops FUTURE redemptions), a
        deliberate revoke means "stop this now" — immediately cut off
        everyone currently benefiting from it, not only new redeemers.
        Returns the user_ids actually revoked.
        """
        revoked_user_ids = []
        async for r in self.db["access_code_redemptions"].find({"code": code, "revoked_at": None}):
            if await self.revoke_one_redemption(code, r["user_id"]):
                revoked_user_ids.append(r["user_id"])
        return revoked_user_ids

    async def revoke_one_redemption(self, code: str, user_id: str) -> bool:
        """
        Admin action: revoke ONE specific redeemer's access to `code`,
        without touching the code itself or anyone else redeemed on it —
        the counterpart to the admin restore endpoint. Thin public wrapper
        around _revoke_comp_grant, scoped by code the same way a whole-code
        revoke is, so it can never clobber a different grant this person
        has since moved to.
        """
        return await self._revoke_comp_grant(user_id, reason="admin_revoked", code=code)

    # ==================== PRD 6.3: Payment Flow - Credit Allocation ====================

    async def allocate_credits(
        self,
        user_id: str,
        tier_id: str,
        credits: int,
        reason: str = "subscription"
    ) -> UserCreditWallet:
        """
        Allocate credits to user after successful payment
        PRD 6.3: On success: Assign credits, Activate subscription

        Credit Rollover Logic (like mobile data):
        - On RENEWAL (before expiry): Unused subscription credits roll over + new credits added
        - On RE-SUBSCRIPTION (after expiry): Old credits frozen, only new credits allocated
        - Frozen credits remain visible but unusable
        - Bonus credits always preserved (never freeze)
        """
        existing_wallet = await self.get_user_wallet(user_id)

        if existing_wallet:
            # Existing subscriber - renewal or upgrade
            balance_before = existing_wallet.credits_remaining

            # Get current credits breakdown
            current_bonus = getattr(existing_wallet, 'bonus_credits', 0)
            current_subscription = getattr(existing_wallet, 'subscription_credits', 0)
            current_frozen = getattr(existing_wallet, 'frozen_credits', 0)
            current_used = existing_wallet.credits_used

            # Check if subscription expired (next_renewal date passed)
            now = datetime.utcnow()
            next_renewal = existing_wallet.next_renewal or now
            subscription_expired = now > next_renewal

            # Check if this is a renewal (same tier) or new purchase
            is_renewal = existing_wallet.subscription_tier == tier_id

            if subscription_expired:
                # Subscription LAPSED - freeze old subscription credits, start fresh
                # Like mobile data: expired credits become unusable but visible
                frozen_amount = current_subscription  # Move unused subscription credits to frozen
                new_frozen = current_frozen + frozen_amount
                new_subscription = credits  # Only new credits, no rollover
                new_bonus = current_bonus  # Bonus never freezes
                new_used = 0  # Reset usage counter
                print(f"⚠️ Subscription expired for {user_id}. Froze {frozen_amount} credits. New allocation: {credits}")
            elif is_renewal:
                # On-time RENEWAL - roll over unused subscription credits + add new
                new_frozen = current_frozen  # Keep existing frozen (doesn't unfreeze)
                new_subscription = current_subscription + credits  # Rollover + new credits
                new_bonus = current_bonus
                new_used = 0  # Reset usage counter
                print(f"✅ On-time renewal for {user_id}. Rolled over {current_subscription} + added {credits} = {new_subscription}")
            else:
                # UPGRADE/DOWNGRADE - keep current subscription credits + add new
                new_frozen = current_frozen
                new_subscription = current_subscription + credits
                new_bonus = current_bonus
                new_used = current_used  # Keep existing usage
                print(f"🔄 Plan change for {user_id}. Current {current_subscription} + new {credits} = {new_subscription}")

            # Calculate totals (frozen credits NOT included in usable credits)
            new_total = new_bonus + new_subscription  # Frozen not counted
            new_remaining = new_total - new_used

            await self.user_credits_collection.update_one(
                {"user_id": user_id},
                {
                    "$set": {
                        "bonus_credits": new_bonus,
                        "subscription_credits": new_subscription,
                        "frozen_credits": new_frozen,
                        "total_credits": new_total,
                        "credits_used": new_used,
                        "credits_remaining": new_remaining,
                        "subscription_tier": tier_id,
                        "next_renewal": datetime.utcnow() + timedelta(days=30),
                        "updated_at": datetime.utcnow()
                    }
                }
            )

            # Log allocation transaction
            transaction = CreditTransaction(
                user_id=user_id,
                type="allocation",
                amount=credits,
                balance_before=balance_before,
                balance_after=new_remaining,
                reason=reason,
                created_at=datetime.utcnow()
            )

        else:
            # New subscriber - create wallet
            wallet = await self.create_wallet(user_id, credits, tier_id)

            # Log initial allocation
            transaction = CreditTransaction(
                user_id=user_id,
                type="allocation",
                amount=credits,
                balance_before=0,
                balance_after=credits,
                reason=reason,
                created_at=datetime.utcnow()
            )

        await self.credit_transactions_collection.insert_one(
            transaction.dict(exclude_none=True)
        )

        return await self.get_user_wallet(user_id)

    # ==================== Transaction History ====================

    async def get_transaction_history(
        self,
        user_id: str,
        limit: int = 50
    ) -> List[Dict]:
        """
        Get user's credit transaction history
        PRD 11: Must log all credit usage events & retry actions
        """
        cursor = self.credit_transactions_collection.find(
            {"user_id": user_id}
        ).sort("created_at", -1).limit(limit)

        transactions = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            transactions.append(doc)

        return transactions

    # ==================== PRD 8: Credit Exhaustion Behavior ====================

    async def is_blocked(self, user_id: str) -> bool:
        """
        Check if user should be blocked from generating content
        PRD 8: When credits = 0, block new campaign generation
        """
        wallet = await self.get_user_wallet(user_id)

        if not wallet:
            return True  # No wallet = never subscribed = blocked

        return wallet.credits_remaining == 0

    # ==================== Admin/System Methods ====================

    async def refund_credit(
        self,
        user_id: str,
        campaign_id: str,
        reason: str = "refund",
        amount: int = 1,
        notes: Optional[str] = None,
    ) -> bool:
        """
        Refund credits to user's wallet (for failed campaigns, etc.)
        PRD Section 2 allows for refunds in transaction types

        Refunded credits are added back as bonus_credits (never expire) —
        the same pool add_bonus_credits uses. A deduction may have consumed
        from either subscription_credits or bonus_credits and per-transaction
        provenance isn't tracked, so bonus is the only pool that's always
        safe to credit back regardless of where it originally came from.

        Previously this only decremented credits_used and wrote a computed
        credits_remaining — but get_user_wallet() always recomputes
        credits_remaining fresh as bonus_credits + subscription_credits,
        ignoring credits_used entirely, so that write was silently discarded
        on the next read. The user's actual spendable balance never went up.
        Atomic (single find_one_and_update), matching deduct_credit()'s
        pattern, so a concurrent refund/deduction can't read a stale amount.
        """
        # Compare-and-swap with plain update operators, exactly like deduct_credit(): read the balance, compute
        # the new one, write it back only if the balance is still what was read, and retry if someone else
        # changed it in between. This used to be an update PIPELINE (array-form find_one_and_update), which our
        # DocumentDB clusters (older than 5.0) reject outright ("Failed to parse update") - the same failure
        # deduct_credit() was rewritten to avoid. A refund that throws is a customer who paid for nothing.
        updated = None
        for _attempt in range(8):
            wallet = await _primary(self.user_credits_collection).find_one(
                {"user_id": user_id},
                {"subscription_credits": 1, "bonus_credits": 1, "credits_used": 1},
            )
            if not wallet:
                # No wallet for this user - never subscribed, nothing to refund into.
                return False
            sub = wallet.get("subscription_credits") or 0
            bonus = wallet.get("bonus_credits") or 0
            used = wallet.get("credits_used") or 0
            bonus_after = bonus + amount
            remaining_after = sub + bonus_after
            match_filter = {
                "user_id": user_id,
                "subscription_credits": (
                    sub if wallet.get("subscription_credits") is not None else {"$in": [None, sub]}
                ),
                "bonus_credits": (
                    bonus if wallet.get("bonus_credits") is not None else {"$in": [None, bonus]}
                ),
            }
            updated = await self.user_credits_collection.find_one_and_update(
                match_filter,
                {
                    "$set": {
                        "bonus_credits": bonus_after,
                        "credits_used": max(used - amount, 0),
                        "total_credits": remaining_after,
                        "credits_remaining": remaining_after,
                        "updated_at": datetime.utcnow(),
                    }
                },
                return_document=ReturnDocument.AFTER,
            )
            if updated:
                break

        if not updated:
            # Lost every race under contention: report it so the caller can follow up, rather than guess.
            return False

        balance_after = updated["credits_remaining"]
        balance_before = balance_after - amount

        # Log refund transaction
        transaction = CreditTransaction(
            user_id=user_id,
            type="refund",
            amount=amount,
            balance_before=balance_before,
            balance_after=balance_after,
            reason=reason,
            campaign_id=campaign_id,
            notes=notes,
            wallet="paid",
            created_at=datetime.utcnow()
        )

        await self.credit_transactions_collection.insert_one(
            transaction.dict(exclude_none=True)
        )

        return True

    async def admin_set_subscription(
        self,
        user_id: str,
        plan_tier_id: str,
        credits_monthly: int,
        duration_days: int,
        notes: Optional[str] = None,
    ) -> UserCreditWallet:
        """
        Directly grant a user a subscription tier — the actual "assign this
        user a plan" action, distinct from admin_adjust_credits above.
        Adjusting bonus_credits was never meant to imply a plan change (a
        support credit and a plan upgrade are different things), which is
        why topping a user up to 20 credits via that endpoint alone never
        made the admin panel stop showing "free".

        Writes subscription_tier/subscription_credits/dates exactly like a
        real purchase or an access-code redemption would (see
        admin_router.redeem_access_code) — SubscriptionService.expire_subscriptions()
        already lapses ANY wallet past its end_date back to free regardless
        of how it got its tier, so day `duration_days` falls back to free
        automatically through that existing mechanism; no new cron job.

        subscription_source="admin_grant" (not "access_code") deliberately
        keeps this OUT of deduct_credit's access-code-specific "auto-revoke
        the instant credits hit 0" rule — an admin grant behaves like a paid
        plan for that purpose: the tier stays until end_date even if its
        credits run out first.

        credits_remaining/total_credits are never set directly here —
        get_user_wallet() always recomputes them as bonus_credits +
        subscription_credits on read, exactly like the access-code grant
        path already relies on.
        """
        now = datetime.utcnow()
        end_date = now + timedelta(days=duration_days)
        wallet = await self.get_user_wallet(user_id)
        balance_before = wallet.credits_remaining if wallet else 0

        await self.user_credits_collection.update_one(
            {"user_id": user_id},
            {
                "$set": {
                    "subscription_tier": plan_tier_id,
                    "subscription_credits": credits_monthly,
                    "subscription_source": "admin_grant",
                    "billing_cycle": "monthly",
                    "start_date": now,
                    "end_date": end_date,
                    "next_renewal": None,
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

        bonus_credits = wallet.bonus_credits if wallet else 0
        balance_after = bonus_credits + credits_monthly

        await self.credit_transactions_collection.insert_one(
            CreditTransaction(
                user_id=user_id,
                type="admin_adjustment",
                amount=credits_monthly,
                balance_before=balance_before,
                balance_after=balance_after,
                reason="admin_adjustment",
                notes=(
                    f"Granted '{plan_tier_id}' plan for {duration_days} days"
                    + (f" — {notes}" if notes else "")
                ),
                created_at=now,
            ).dict(exclude_none=True)
        )

        return await self.get_user_wallet(user_id)

    async def admin_clear_subscription(self, user_id: str, notes: Optional[str] = None) -> UserCreditWallet:
        """
        Revert a user to free — the undo for admin_set_subscription (e.g. the
        wrong tier was picked). Mirrors exactly what
        SubscriptionService.expire_subscriptions() does to a wallet whose
        end_date has passed: clears the subscription fields, keeps
        bonus_credits untouched.
        """
        now = datetime.utcnow()
        wallet = await self.get_user_wallet(user_id)
        balance_before = wallet.credits_remaining if wallet else 0
        bonus_credits = wallet.bonus_credits if wallet else 0

        await self.user_credits_collection.update_one(
            {"user_id": user_id},
            {
                "$set": {
                    "subscription_tier": None,
                    "subscription_credits": 0,
                    "subscription_source": None,
                    "billing_cycle": "monthly",
                    "start_date": None,
                    "end_date": None,
                    "next_renewal": None,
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

        await self.credit_transactions_collection.insert_one(
            CreditTransaction(
                user_id=user_id,
                type="admin_adjustment",
                amount=0,
                balance_before=balance_before,
                balance_after=bonus_credits,
                reason="admin_adjustment",
                notes="Cleared subscription — reverted to free" + (f" — {notes}" if notes else ""),
                created_at=now,
            ).dict(exclude_none=True)
        )

        return await self.get_user_wallet(user_id)


def _primary(collection):
    """The same collection, read from the primary (where the write just went). Kept as it is
    where that isn't offered as the same kind of collection (in-memory test databases)."""
    if not hasattr(collection, "with_options"):
        return collection
    primary = collection.with_options(read_preference=ReadPreference.PRIMARY)
    return primary if type(primary) is type(collection) else collection


# Singleton instance
credit_service = CreditService()


def monthly_credits_for(tier_id: Optional[str]) -> int:
    """A plan's monthly credits (SubscriptionService.PLANS); the entry plan's for anything without one
    (custom credits only, an unknown tier)."""
    from app.services.SubscriptionService import SubscriptionService
    plans = {p[0]: p[3] for p in SubscriptionService.PLANS}
    return plans.get(tier_id or "", SubscriptionService.PLANS[0][3])


def low_balance_level(monthly_credits: int) -> int:
    """"Running low" = 10% of the plan's monthly credits, rounded up (Starter 45 → 5, Growth 75 → 8,
    Pro 130 → 13, Agency 220 → 22, the 10-credit trial → 1)."""
    import math
    return max(1, math.ceil(monthly_credits * 0.10))


async def notify_balance_crossing(db, user_id: str, before: float, after: float,
                                  monthly_credits: Optional[int] = None) -> None:
    """`db` may be a callable returning the database, so even reaching it happens inside the guard below."""
    """Tell the customer, once, when a deduction takes their balance down to the low level or to zero
    ("Notify customers when their balance is running low and when credits are exhausted"). Only on the
    crossing itself, never on every deduction below it. Never raises: a notification must not undo a charge."""
    try:
        low = low_balance_level(monthly_credits or monthly_credits_for(None))
        if not (after <= 0 < before or after <= low < before):
            return
        if callable(db):
            db = db()
        from app.services import brand_notifier
        if after <= 0 < before:
            await brand_notifier.notify(
                db, user_id, None, "credits_exhausted", "You've used all your credits",
                "Your credits are used up, so new content can't be generated until you top up or your plan "
                "renews. Anything already scheduled still posts.",
                link="/workspace/?tab=billing", dedupe_key="credits_exhausted", dedupe_hours=1)
        elif after <= low < before:
            await brand_notifier.notify(
                db, user_id, None, "credits_low", "Your credits are running low",
                f"You have {int(after)} credit{'' if int(after) == 1 else 's'} left. Top up or upgrade so "
                "generating content isn't interrupted.",
                link="/workspace/?tab=billing", dedupe_key="credits_low", dedupe_hours=1)
    except Exception as e:
        print(f"[Credits] balance notification failed for {user_id}: {e}", flush=True)
