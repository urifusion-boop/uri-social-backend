"""
Payment Gateway Service - SQUAD Integration
Strictly aligned with PRICING PRD V1

Handles payment processing:
- SQUAD payment initialization (PRD 6.3)
- Payment verification (PRD 6.4)
- Webhook handling (PRD 6.3)
- Failure handling (PRD 6.4)
"""
import secrets
import httpx
import hashlib
import hmac
import json
from typing import Optional, Dict
from datetime import datetime
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument
from app.database import get_db
from app.domain.models.billing_models import (
    PaymentTransaction,
    InitializePaymentResponse
)
from app.services.SubscriptionService import subscription_service
from app.services.TrialService import trial_service
from app.services.CreditService import credit_service
from app.core.config import settings


class WebhookSignatureError(ValueError):
    """The webhook could not be proven to come from Squad."""


class PaymentService:
    """
    Payment processing via SQUAD gateway
    PRD Section 6: Billing System Requirements
    """

    # Fixed price for the "buy N custom credits" flow — a one-off bonus-credit
    # top-up, separate from the subscription tiers. In dollars it's the live
    # equivalent (custom_credit_usd_amount).
    # The Starter plan's rate (see SubscriptionService.CUSTOM_PRICE_PER_CREDIT), never a separate number.
    from app.services.SubscriptionService import SubscriptionService as _Sub
    CUSTOM_CREDIT_PRICE_NGN = _Sub.CUSTOM_PRICE_PER_CREDIT

    def __init__(self):
        self._db: Optional[AsyncIOMotorDatabase] = None

        # Store all credentials (we'll select dynamically based on mode)
        self.sandbox_secret_key = getattr(settings, 'SQUAD_SANDBOX_SECRET_KEY', '')
        self.sandbox_public_key = getattr(settings, 'SQUAD_SANDBOX_PUBLIC_KEY', '')
        self.live_secret_key = getattr(settings, 'SQUAD_LIVE_SECRET_KEY', '')
        self.live_public_key = getattr(settings, 'SQUAD_LIVE_PUBLIC_KEY', '')

        # Default mode from environment (fallback)
        self.default_mode = getattr(settings, 'SQUAD_MODE', 'sandbox').lower()

        print(f"🔐 SQUAD Payment Gateway initialized (default: {self.default_mode.upper()})")

        # User-facing callback URL (where users return after payment).
        # Trailing slash matters: the frontend is a static export where every
        # route is its own folder (/workspace/index.html) — a request without
        # the slash 404s outright instead of loading the app (this is exactly
        # what broke a real customer's post-payment redirect).
        web_app_url = (getattr(settings, 'WEB_APP_URL', '') or 'https://www.urisocial.com').strip("'\"")
        self.callback_url = f'{web_app_url}/workspace/?tab=billing'

    async def _get_current_mode(self) -> str:
        """Get current Squad mode from config (production: always use config value)"""
        # Production: Always use config.py value, no database override
        return self.default_mode

    async def _get_squad_credentials(self):
        """Get Squad credentials based on current mode"""
        mode = await self._get_current_mode()

        if mode == 'live':
            return {
                'secret_key': self.live_secret_key,
                'public_key': self.live_public_key,
                'api_url': 'https://api-d.squadco.com',
                'mode': 'live'
            }
        else:
            return {
                'secret_key': self.sandbox_secret_key,
                'public_key': self.sandbox_public_key,
                'api_url': 'https://sandbox-api-d.squadco.com',
                'mode': 'sandbox'
            }

    @property
    def db(self) -> AsyncIOMotorDatabase:
        # Never cache the live handle beyond this call — see CreditService.db
        # for why: a cached reference here survives a DocumentDB password
        # rotation with the dead old password baked in, which took prod down.
        # _db only ever holds a value in tests, which inject a substitute.
        return self._db if self._db is not None else get_db()

    @property
    def payment_transactions_collection(self):
        return self.db["payment_transactions"]

    # ==================== PRD 6.3: Payment Flow ====================

    async def initialize_payment(
        self,
        user_id: str,
        tier_id: str,
        user_email: str,
        billing_cycle: str = "monthly",
        currency: str = "NGN",
        test_amount: int = None,
        test_credits: int = None
    ) -> InitializePaymentResponse:
        """
        Initialize SQUAD payment checkout with billing cycle and currency support
        PRD: Subscription Plan Upgrade (Multi-Duration with 5% Bulk Discount)
        Sections 6.3 & 8.2: Payment Flow + Payment Logic + Multi-currency

        1. User selects plan, billing cycle, and currency
        2. Calculate price with 5% discount for multi-month
        3. Payment processed via SQUAD in selected currency (NGN or USD)
        4. On success: Assign credits, Activate subscription

        Args:
            user_id: User making payment
            tier_id: Subscription tier to purchase
            user_email: User email for payment
            billing_cycle: "monthly"|"3_months"|"6_months"|"12_months"
            currency: "NGN" or "USD" (default: "NGN")
            test_amount: Custom test amount (only for tier_id='test')
            test_credits: Custom test credits (only for tier_id='test')
        """
        # Handle test tier with custom amounts (temporary testing feature)
        if tier_id == 'test':
            print(f"🧪 TEST PAYMENT: amount={test_amount}, credits={test_credits}, currency={currency}, user={user_id}")
            if not test_amount or not test_credits:
                raise ValueError(f"test_amount and test_credits required for test tier (received: amount={test_amount}, credits={test_credits})")

            amount = test_amount
            credits = test_credits
            currency_symbol = "$" if currency == "USD" else "₦"
            print(f"💰 Test Payment: {currency_symbol}{amount:,} {currency} ({credits} credits)")
        else:
            # Validate tier
            validation = await subscription_service.validate_tier_purchase(user_id, tier_id)
            if not validation["valid"]:
                raise ValueError(validation["message"])

            tier = validation["tier"]

            # Calculate price and credits based on billing cycle and currency (PRD Section 6 & 8.2)
            if currency == "USD":
                base_price = tier.price_usd_monthly
            else:
                base_price = tier.price_ngn_monthly

            amount = subscription_service.calculate_price(base_price, billing_cycle)
            credits = subscription_service.calculate_credits(tier.credits_monthly, billing_cycle)

            currency_symbol = "$" if currency == "USD" else "₦"
            print(f"💰 Payment: {tier.name} - {billing_cycle} - {currency_symbol}{amount:,} {currency} ({credits} credits)")

        # Generate unique transaction reference
        transaction_ref = f"URI_{user_id[:8]}_{tier_id.upper()}_{billing_cycle.upper()}_{currency}_{int(datetime.utcnow().timestamp())}_{secrets.token_hex(6)}"

        # Create pending payment transaction (PRD Section 8.1 & 8.2)
        payment = PaymentTransaction(
            user_id=user_id,
            transaction_ref=transaction_ref,
            amount=amount,
            currency=currency,
            status="pending",
            gateway="squad",
            subscription_tier=tier_id,
            billing_cycle=billing_cycle,
            credits_allocated=credits,
            created_at=datetime.utcnow()
        )

        await self.payment_transactions_collection.insert_one(
            payment.dict(exclude_none=True)
        )

        # Get current Squad credentials (dynamic mode switching)
        creds = await self._get_squad_credentials()
        print(f"💳 Initializing payment in {creds['mode'].upper()} mode")

        # Initialize SQUAD payment
        try:
            async with httpx.AsyncClient() as client:
                headers = {
                    "Authorization": f"Bearer {creds['secret_key']}",
                    "Content-Type": "application/json"
                }

                # SQUAD API payload structure (per official docs)
                # Note: Sandbox doesn't accept "meta" field, only live does
                # IMPORTANT: SQUAD expects amount in smallest unit (Kobo for NGN, Cents for USD)
                # 1 Naira = 100 Kobo, 1 Dollar = 100 Cents
                payload = {
                    "email": user_email,
                    "amount": amount * 100,  # Convert to smallest unit (Kobo/Cents)
                    "currency": currency,  # NGN or USD
                    "initiate_type": "inline",  # Required: opens payment modal
                    "transaction_ref": transaction_ref,
                    "callback_url": self.callback_url
                }

                response = await client.post(
                    f"{creds['api_url']}/transaction/initiate",
                    json=payload,
                    headers=headers,
                    timeout=30.0
                )

                response_data = response.json()

                # SQUAD response structure: { "status": 200, "success": true, "message": "", "data": { "checkout_url": "..." } }
                if response.status_code == 200 and response_data.get("success"):
                    # Extract checkout URL from SQUAD response
                    data = response_data.get("data", {})
                    checkout_url = data.get("checkout_url") or data.get("authorization_url")  # Some gateways use authorization_url

                    if not checkout_url:
                        raise Exception(f"SQUAD response missing checkout_url: {response_data}")

                    return InitializePaymentResponse(
                        payment_url=checkout_url,
                        transaction_ref=transaction_ref,
                        amount=amount,
                        email=user_email,
                        currency=currency,
                        public_key=creds['public_key']
                    )
                else:
                    # PRD 6.4: Failure Handling
                    await self._mark_payment_failed(transaction_ref, response_data)
                    raise Exception(f"SQUAD initialization failed: {response_data.get('message')}")

        except httpx.RequestError as e:
            await self._mark_payment_failed(transaction_ref, {"error": str(e)})
            raise Exception(f"Payment gateway connection failed: {str(e)}")

    # ==================== Custom Credit Purchase (pay-per-credit top-up) ====================

    async def initialize_custom_credit_payment(
        self,
        user_id: str,
        user_email: str,
        quantity: int,
        currency: str = "NGN",
    ) -> InitializePaymentResponse:
        """
        Initialize a SQUAD checkout for an arbitrary quantity of bonus credits
        at a fixed price (CUSTOM_CREDIT_PRICE_NGN per credit), or in USD at the
        live equivalent the billing page shows (custom_credit_usd_amount).

        Unlike initialize_payment (subscription tiers), this isn't tied to a
        tier/billing_cycle — it's a one-off top-up that adds `quantity`
        bonus_credits to the wallet on completion (see
        _complete_custom_credit_purchase). Reuses the same SQUAD
        initiate/verify/webhook plumbing as the subscription flow, disambiguated
        via `purchase_type` on the PaymentTransaction doc.
        """
        if quantity < 1:
            raise ValueError("quantity must be at least 1")

        if currency == "USD":
            amount = await self.custom_credit_usd_amount(quantity)
            print(f"💰 Custom credit purchase: {quantity} credits = ${amount:,} USD (user={user_id})")
        else:
            currency = "NGN"
            amount = quantity * self.CUSTOM_CREDIT_PRICE_NGN
            print(f"💰 Custom credit purchase: {quantity} credits × ₦{self.CUSTOM_CREDIT_PRICE_NGN} = ₦{amount:,} (user={user_id})")

        # Generate unique transaction reference (CREDITS-prefixed so it's
        # visually distinguishable from subscription refs in payment history/logs)
        transaction_ref = f"URI_CREDITS_{user_id[:8]}_{quantity}_{int(datetime.utcnow().timestamp())}_{secrets.token_hex(6)}"

        # Create pending payment transaction
        payment = PaymentTransaction(
            user_id=user_id,
            transaction_ref=transaction_ref,
            amount=amount,
            currency=currency,
            status="pending",
            gateway="squad",
            purchase_type="custom_credits",
            credit_quantity=quantity,
            created_at=datetime.utcnow()
        )

        await self.payment_transactions_collection.insert_one(
            payment.dict(exclude_none=True)
        )

        # Get current Squad credentials (dynamic mode switching)
        creds = await self._get_squad_credentials()
        print(f"💳 Initializing custom credit payment in {creds['mode'].upper()} mode")

        # Initialize SQUAD payment (same payload shape/flow as initialize_payment)
        try:
            async with httpx.AsyncClient() as client:
                headers = {
                    "Authorization": f"Bearer {creds['secret_key']}",
                    "Content-Type": "application/json"
                }

                payload = {
                    "email": user_email,
                    "amount": amount * 100,  # Kobo
                    "currency": currency,
                    "initiate_type": "inline",
                    "transaction_ref": transaction_ref,
                    "callback_url": self.callback_url
                }

                response = await client.post(
                    f"{creds['api_url']}/transaction/initiate",
                    json=payload,
                    headers=headers,
                    timeout=30.0
                )

                response_data = response.json()

                if response.status_code == 200 and response_data.get("success"):
                    data = response_data.get("data", {})
                    checkout_url = data.get("checkout_url") or data.get("authorization_url")

                    if not checkout_url:
                        raise Exception(f"SQUAD response missing checkout_url: {response_data}")

                    return InitializePaymentResponse(
                        payment_url=checkout_url,
                        transaction_ref=transaction_ref,
                        amount=amount,
                        email=user_email,
                        currency=currency,
                        public_key=creds['public_key']
                    )
                else:
                    await self._mark_payment_failed(transaction_ref, response_data)
                    raise Exception(f"SQUAD initialization failed: {response_data.get('message')}")

        except httpx.RequestError as e:
            await self._mark_payment_failed(transaction_ref, {"error": str(e)})
            raise Exception(f"Payment gateway connection failed: {str(e)}")

    async def custom_credit_usd_amount(self, quantity: int) -> int:
        """What `quantity` custom credits cost in whole dollars: the same per-credit dollar price the
        billing page gets on the custom plan, so the checkout charges exactly what the button said."""
        from app.services import fx_rate
        tier = await subscription_service.get_tier_by_id("custom")
        per_credit = (tier.price_usd_per_credit if tier else None) or fx_rate.usd_per_credit(
            self.CUSTOM_CREDIT_PRICE_NGN, await fx_rate.usd_rate(self.db))
        return fx_rate.usd_total(quantity, per_credit)

    async def initialize_onebox_payment(
        self, user_id: str, user_email: str, workspace_id: str, plan: dict
    ) -> InitializePaymentResponse:
        """Squad checkout for a Onebox inbox plan, bought for one workspace. One-off like
        the content plans: it buys a period, and paying again renews it."""
        amount = int(plan["price_ngn"])
        if amount < 1:
            raise ValueError("This plan has no price set.")
        transaction_ref = f"URI_OBX_{workspace_id[-8:]}_{plan['plan_id'].upper()}_{int(datetime.utcnow().timestamp())}_{secrets.token_hex(6)}"
        payment = PaymentTransaction(
            user_id=user_id, transaction_ref=transaction_ref, amount=amount, currency="NGN",
            status="pending", gateway="squad", purchase_type="onebox",
            workspace_id=workspace_id, onebox_plan_id=plan["plan_id"], created_at=datetime.utcnow())
        await self.payment_transactions_collection.insert_one(payment.dict(exclude_none=True))

        creds = await self._get_squad_credentials()
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    f"{creds['api_url']}/transaction/initiate",
                    json={"email": user_email, "amount": amount * 100, "currency": "NGN",
                          "initiate_type": "inline", "transaction_ref": transaction_ref,
                          "callback_url": self.callback_url},
                    headers={"Authorization": f"Bearer {creds['secret_key']}", "Content-Type": "application/json"},
                    timeout=30.0)
            data = response.json()
        except httpx.RequestError as e:
            await self._mark_payment_failed(transaction_ref, {"error": str(e)})
            raise Exception(f"Payment gateway connection failed: {str(e)}")
        if response.status_code == 200 and data.get("success"):
            d = data.get("data", {})
            url = d.get("checkout_url") or d.get("authorization_url")
            if not url:
                raise Exception(f"SQUAD response missing checkout_url: {data}")
            return InitializePaymentResponse(payment_url=url, transaction_ref=transaction_ref, amount=amount,
                                             email=user_email, currency="NGN", public_key=creds["public_key"])
        await self._mark_payment_failed(transaction_ref, data)
        raise Exception(f"SQUAD initialization failed: {data.get('message')}")

    async def _complete_onebox_purchase(self, transaction_ref: str, squad_response: Dict) -> None:
        """Activate the workspace's Onebox plan. Claimed atomically, like every other
        completion here, so the poll and the webhook can't both activate it."""
        payment_doc = await self.payment_transactions_collection.find_one_and_update(
            {"transaction_ref": transaction_ref, "status": {"$ne": "completed"}},
            {"$set": {"status": "completed", "completed_at": datetime.utcnow(), "squad_response": squad_response}},
            return_document=ReturnDocument.BEFORE)
        if not payment_doc:
            return
        from app.agents.inbox import onebox
        from app.database import get_db
        db = get_db()
        plan = next((p for p in await onebox.list_plans(db, include_inactive=True)
                     if p["plan_id"] == payment_doc.get("onebox_plan_id")), None)
        if not plan:
            raise ValueError(f"Onebox plan not found: {payment_doc.get('onebox_plan_id')}")
        await onebox.activate_plan(db, payment_doc["workspace_id"], plan)

    # ==================== Payment Verification ====================

    async def verify_payment(self, transaction_ref: str) -> bool:
        """
        Verify payment status with SQUAD
        PRD 6.3: On success: Assign credits, Activate subscription
        """
        # Get payment transaction
        payment_doc = await self.payment_transactions_collection.find_one(
            {"transaction_ref": transaction_ref}
        )

        if not payment_doc:
            return False

        # If already completed, return true
        if payment_doc["status"] == "completed":
            return True

        # Get current Squad credentials (dynamic mode switching)
        creds = await self._get_squad_credentials()

        # Verify with SQUAD
        try:
            async with httpx.AsyncClient() as client:
                headers = {
                    "Authorization": f"Bearer {creds['secret_key']}"
                }

                response = await client.get(
                    f"{creds['api_url']}/transaction/verify/{transaction_ref}",
                    headers=headers,
                    timeout=30.0
                )

                response_data = response.json()

                if response.status_code == 200 and response_data.get("success"):
                    transaction_data = response_data.get("data", {})
                    transaction_status = transaction_data.get("transaction_status")

                    if transaction_status == "success":
                        # Payment successful - route by purchase type
                        if payment_doc.get("purchase_type") == "onebox":
                            await self._complete_onebox_purchase(transaction_ref, response_data)
                        elif payment_doc.get("purchase_type") == "custom_credits":
                            await self._complete_custom_credit_purchase(
                                transaction_ref=transaction_ref,
                                user_id=payment_doc["user_id"],
                                quantity=payment_doc.get("credit_quantity") or 0,
                                squad_response=response_data
                            )
                        else:
                            await self._complete_payment(
                                transaction_ref=transaction_ref,
                                user_id=payment_doc["user_id"],
                                tier_id=payment_doc.get("subscription_tier"),
                                squad_response=response_data
                            )
                        return True
                    elif transaction_status in ["failed", "cancelled"]:
                        await self._mark_payment_failed(transaction_ref, response_data)
                        return False

        except httpx.RequestError as e:
            print(f"Payment verification error: {str(e)}")
            return False

        return False

    async def _complete_payment(
        self,
        transaction_ref: str,
        user_id: str,
        tier_id: str,
        squad_response: Dict
    ) -> None:
        """
        Complete payment and activate subscription with billing cycle support
        PRD: Subscription Plan Upgrade (Multi-Duration with 5% Bulk Discount)
        Sections 6.3 & 8.2 & 8.3: Payment Flow + Payment Logic + Subscription Lifecycle

        IMPORTANT: Preserves trial credits as bonus credits when trial user subscribes
        """
        # Atomically claim this transaction for completion. verify_payment
        # (frontend poll) and handle_webhook (SQUAD callback) can both race to
        # complete the same transaction_ref — a plain find_one check followed
        # by a separate update_one (the previous approach) leaves a window
        # where both callers can read "not yet completed" and both proceed to
        # re-allocate credits. Folding the check into the update's filter
        # makes only the first caller actually match and get a document back;
        # the loser gets None and returns without touching credits.
        payment_doc = await self.payment_transactions_collection.find_one_and_update(
            {"transaction_ref": transaction_ref, "status": {"$ne": "completed"}},
            {
                "$set": {
                    "status": "completed",
                    "completed_at": datetime.utcnow(),
                    "squad_response": squad_response
                }
            },
            return_document=ReturnDocument.BEFORE,
        )

        if not payment_doc:
            # Either this transaction_ref doesn't exist, or another caller
            # already completed it — check which, purely to raise the right
            # error; the correctness guard above already closed the race.
            existing = await self.payment_transactions_collection.find_one(
                {"transaction_ref": transaction_ref}
            )
            if not existing:
                raise ValueError(f"Payment transaction not found: {transaction_ref}")
            return

        billing_cycle = payment_doc.get("billing_cycle", "monthly")
        credits_allocated = payment_doc.get("credits_allocated")

        # Unused trial credits move to the wallet as bonus credits (they never
        # expire) and the trial closes: plan 20 + trial 10 shows 30, not 40.
        remaining_trial_credits = await trial_service.take_trial_credits_for_subscription(user_id)
        if remaining_trial_credits:
            print(f"💎 Preserving {remaining_trial_credits} trial credits as bonus for user {user_id}")

        # Calculate subscription lifecycle dates (PRD 8.3)
        start_date = datetime.utcnow()
        end_date = subscription_service.calculate_end_date(start_date, billing_cycle)
        next_renewal = end_date

        print(f"🎯 Subscription: {tier_id} - {billing_cycle} - {credits_allocated} credits")
        print(f"📅 Lifecycle: {start_date.date()} to {end_date.date()}")

        # Get existing wallet or create new one
        existing_wallet = await credit_service.get_user_wallet(user_id)

        if existing_wallet:
            # Update existing wallet with new subscription (PRD 8.4: Mid-cycle upgrade resets)
            await credit_service.user_credits_collection.update_one(
                {"user_id": user_id},
                {
                    "$set": {
                        "subscription_credits": credits_allocated,
                        "total_credits": credits_allocated + existing_wallet.bonus_credits,
                        "credits_remaining": credits_allocated + existing_wallet.bonus_credits - existing_wallet.credits_used,
                        "subscription_tier": tier_id,
                        "billing_cycle": billing_cycle,
                        "start_date": start_date,
                        "end_date": end_date,
                        "next_renewal": next_renewal,
                        "updated_at": datetime.utcnow()
                    }
                }
            )
        else:
            # Create new wallet
            from app.domain.models.billing_models import UserCreditWallet
            new_wallet = UserCreditWallet(
                user_id=user_id,
                subscription_credits=credits_allocated,
                bonus_credits=0,
                total_credits=credits_allocated,
                credits_used=0,
                credits_remaining=credits_allocated,
                subscription_tier=tier_id,
                billing_cycle=billing_cycle,
                start_date=start_date,
                end_date=end_date,
                next_renewal=next_renewal,
                created_at=datetime.utcnow(),
                updated_at=datetime.utcnow()
            )
            await credit_service.user_credits_collection.insert_one(new_wallet.dict(exclude_none=True))

        # Add trial credits as bonus credits after subscription is created
        if remaining_trial_credits > 0:
            await credit_service.add_bonus_credits(
                user_id=user_id,
                bonus_amount=remaining_trial_credits,
                reason="trial_credits_preserved"
            )
            print(f"✅ Added {remaining_trial_credits} bonus credits from trial")

        print(f"✅ Subscription activated successfully")

    async def _complete_custom_credit_purchase(
        self,
        transaction_ref: str,
        user_id: str,
        quantity: int,
        squad_response: Dict
    ) -> None:
        """
        Complete a custom credit purchase: mark the payment completed and add
        `quantity` bonus credits (never expire) to the user's wallet.

        Idempotent — verify_payment (frontend poll) and handle_webhook (SQUAD
        server callback) can both race to complete the same transaction_ref.
        Atomically claim the transaction via the update's own filter (rather
        than a separate find_one check + update_one) so only the first caller
        to actually match gets a document back — the loser gets None and
        returns without re-crediting, closing the same race
        _complete_payment() is guarded against.
        """
        payment_doc = await self.payment_transactions_collection.find_one_and_update(
            {"transaction_ref": transaction_ref, "status": {"$ne": "completed"}},
            {
                "$set": {
                    "status": "completed",
                    "completed_at": datetime.utcnow(),
                    "squad_response": squad_response
                }
            },
            return_document=ReturnDocument.BEFORE,
        )

        if not payment_doc:
            existing = await self.payment_transactions_collection.find_one(
                {"transaction_ref": transaction_ref}
            )
            if not existing:
                raise ValueError(f"Payment transaction not found: {transaction_ref}")
            # Already completed by the other racer — nothing to do.
            return

        if quantity > 0:
            await credit_service.add_bonus_credits(
                user_id=user_id,
                bonus_amount=quantity,
                reason="custom_credit_purchase"
            )

        print(f"✅ Custom credit purchase completed: +{quantity} bonus credits for user {user_id}")

    async def _mark_payment_failed(
        self,
        transaction_ref: str,
        error_data: Dict
    ) -> None:
        """
        Mark payment as failed
        PRD 6.4: Failure Handling - Do not assign credits, Show payment error, Allow retry
        """
        await self.payment_transactions_collection.update_one(
            {"transaction_ref": transaction_ref},
            {
                "$set": {
                    "status": "failed",
                    "squad_response": error_data,
                    "completed_at": datetime.utcnow()
                }
            }
        )

    # ==================== Webhook Handler ====================

    async def handle_webhook(
        self,
        payload: Dict,
        signature: Optional[str] = None,
        raw_body: Optional[bytes] = None,
    ) -> bool:
        """
        Handle SQUAD webhook callback
        PRD 6.3: SQUAD sends webhook to POST /billing/webhook

        Webhook structure (per SQUAD docs):
        {
            "Event": "charge_successful",
            "TransactionRef": "4678388588A0",
            "Body": {
                "transaction_ref": "4678388588A0",
                "transaction_status": "success" or "Success",
                "amount": 83000,
                "email": "user@example.com",
                ...
            }
        }
        """
        # Fail closed. This route has no login (Squad calls it), and the check used to
        # run only when a signature was supplied: omitting the header skipped it, so
        # anyone could POST a fake "success" for their own checkout and get a plan free.
        if not await self.webhook_signature_valid(raw_body, signature):
            raise WebhookSignatureError("Invalid or missing webhook signature")

        # SQUAD webhook structure: Event + TransactionRef + Body
        transaction_ref = payload.get("TransactionRef") or payload.get("transaction_ref")
        body = payload.get("Body", {})
        transaction_status = body.get("transaction_status", "").lower()  # Normalize to lowercase

        if not transaction_ref:
            raise ValueError("Missing transaction_ref in webhook payload")

        # Get payment record
        payment_doc = await self.payment_transactions_collection.find_one(
            {"transaction_ref": transaction_ref}
        )

        if not payment_doc:
            raise ValueError(f"Payment transaction not found: {transaction_ref}")

        # Handle based on status
        if transaction_status == "success":
            # The webhook body is a claim, not proof: credit only once Squad itself
            # confirms the transaction (verify_payment asks Squad, then completes it
            # exactly once — an already-completed payment just returns True).
            return await self.verify_payment(transaction_ref)
        elif transaction_status in ["failed", "cancelled"]:
            await self._mark_payment_failed(transaction_ref, payload)
            return False

        return False

    async def webhook_signature_valid(self, raw_body: Optional[bytes], signature: Optional[str]) -> bool:
        """Whether the webhook really came from Squad.

        Squad signs the RAW body with HMAC-SHA512 keyed on the merchant secret key and
        sends uppercase hex in `x-squad-encrypted-body`. The raw bytes are hashed, never
        a re-serialised dict (key order and spacing would change the digest). Missing
        body, signature or key all mean "not verified".
        """
        if not raw_body or not signature:
            return False
        creds = await self._get_squad_credentials()
        secret = (creds or {}).get("secret_key") or ""
        if not secret:
            return False
        expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha512).hexdigest().upper()
        return hmac.compare_digest(expected, signature.strip().upper())

    def _verify_webhook_signature(self, payload: Dict, signature: str) -> bool:
        """
        Verify SQUAD webhook signature using HMAC-SHA512

        Per SQUAD docs:
        - Header: x-squad-encrypted-body
        - Algorithm: HMAC SHA512
        - Key: Your secret key
        - Payload: JSON string of the webhook body
        """
        # Serialize payload to JSON string (SQUAD uses JSON.stringify equivalent)
        payload_string = json.dumps(payload, separators=(',', ':'), sort_keys=False)

        # Create HMAC-SHA512 hash
        expected_signature = hmac.new(
            self.squad_secret_key.encode('utf-8'),
            payload_string.encode('utf-8'),
            hashlib.sha512
        ).hexdigest().upper()  # SQUAD sends signature in UPPERCASE

        # Use timing-safe comparison
        return hmac.compare_digest(expected_signature, signature.upper())

    # ==================== Transaction Retrieval ====================

    async def get_payment_transaction(
        self,
        transaction_ref: str
    ) -> Optional[PaymentTransaction]:
        """Get payment transaction by reference"""
        payment_doc = await self.payment_transactions_collection.find_one(
            {"transaction_ref": transaction_ref}
        )

        if not payment_doc:
            return None

        payment_doc["_id"] = str(payment_doc["_id"])
        return PaymentTransaction(**payment_doc)

    async def get_user_payment_history(
        self,
        user_id: str,
        limit: int = 20
    ) -> list[Dict]:
        """Get user's payment history"""
        cursor = self.payment_transactions_collection.find(
            {"user_id": user_id}
        ).sort("created_at", -1).limit(limit)

        payments = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            payments.append(doc)

        return payments


# Singleton instance
payment_service = PaymentService()
