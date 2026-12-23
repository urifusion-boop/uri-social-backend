"""Topping up a delivery balance through Squad, on the same "Uri Social Ads" merchant the ad wallet uses
(client money held to spend for them, kept apart from Uri's subscription revenue).

References start UDELIV_ so the shared Squad webhook can hand these to us. A top-up is credited exactly once,
whichever of verify and webhook lands first; only an explicit failed answer from Squad marks it failed."""
from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Optional

import httpx

from app.agents.catalog.models import utcnow

from . import balance
from .models import TOPUPS, DeliveryError

PREFIX = "UDELIV_"
# Top-ups still waiting are asked about again when the balance is shown: the website forgets the reference when
# Squad sends the owner back (a fresh page load), and Squad's sandbox webhook doesn't reach staging (23 Dec 2026).
CATCH_UP_WITHIN = timedelta(days=2)
CATCH_UP_EVERY = timedelta(seconds=20)
CATCH_UP_MOST = 5
DEFAULT_MIN_TOPUP_NGN = 2000


def is_delivery_payment(payload: dict) -> bool:
    """The ad wallet and delivery balances share one Squad merchant, so one webhook; this says whose it is."""
    ref = (payload or {}).get("TransactionRef") or (payload or {}).get("transaction_ref") or ""
    return str(ref).startswith(PREFIX)


def _setting(name: str, default):
    from app.core.config import settings
    value = getattr(settings, name, None)
    return default if value in (None, "") else value


class DeliveryTopups:
    def __init__(self, db, transport: Optional[httpx.AsyncBaseTransport] = None, creds: Optional[dict] = None):
        self._db, self._transport, self._creds = db, transport, creds

    async def _credentials(self) -> dict:
        if self._creds:
            return self._creds
        from app.agents.jane_ads.payments import _ads_squad_credentials
        return await _ads_squad_credentials()

    async def start(self, business_id: str, amount_ngn: int, email: str) -> dict:
        minimum = int(_setting("DELIVERY_MIN_TOPUP_NGN", DEFAULT_MIN_TOPUP_NGN))
        if not isinstance(amount_ngn, int) or isinstance(amount_ngn, bool) or amount_ngn < minimum:
            raise DeliveryError(f"The smallest top-up is ₦{minimum:,}.", 400, "too_small")
        if not email:
            raise DeliveryError("An email address is needed for the payment receipt.", 400, "no_email")
        creds = await self._credentials()
        reference = f"{PREFIX}{business_id[:8]}_{uuid.uuid4().hex[:12]}"
        await self._db[TOPUPS].insert_one({"_id": reference, "business_id": business_id, "amount": amount_ngn * 100,
                                           "email": email, "status": "pending", "created_at": utcnow()})
        web = _setting("WEB_APP_URL", "https://www.urisocial.com").rstrip("/")
        payload = {"email": email, "amount": amount_ngn * 100, "currency": "NGN", "initiate_type": "inline",
                   "transaction_ref": reference, "callback_url": f"{web}/workspace?tab=inbox&delivery_topup=1"}
        async with httpx.AsyncClient(transport=self._transport, timeout=30.0) as client:
            resp = await client.post(f"{creds['api_url']}/transaction/initiate", json=payload,
                                     headers={"Authorization": f"Bearer {creds['secret_key']}"})
        data = resp.json() if resp.content else {}
        if resp.status_code == 200 and data.get("success"):
            d = data.get("data") or {}
            return {"reference": reference, "amount_ngn": amount_ngn, "checkout_url": d.get("checkout_url") or d.get("authorization_url")}
        await self._db[TOPUPS].update_one({"_id": reference}, {"$set": {"status": "failed", "squad_response": data}})
        why = str(data.get("message") or "").strip()[:200] if isinstance(data, dict) else ""
        print(f"[delivery] Squad refused top-up {reference}: HTTP {resp.status_code} {why or data!r}")
        raise DeliveryError(f"Squad couldn't start the payment{': ' + why if why else ''}. Try again.", 502, "squad_failed")

    async def confirm(self, reference: str, business_id: Optional[str] = None) -> dict:
        query = {"_id": reference, **({"business_id": business_id} if business_id else {})}
        rec = await self._db[TOPUPS].find_one(query)
        if not rec:
            return {"status": "not_found"}
        if rec["status"] == "completed":
            return {"status": "completed", "balance": await balance.get(self._db, rec["business_id"])}
        creds = await self._credentials()
        async with httpx.AsyncClient(transport=self._transport, timeout=30.0) as client:
            resp = await client.get(f"{creds['api_url']}/transaction/verify/{reference}",
                                    headers={"Authorization": f"Bearer {creds['secret_key']}"})
        try:
            data = resp.json()
        except ValueError:
            data = {}
        status = str((data.get("data") or {}).get("transaction_status") or "").lower()
        if resp.status_code == 200 and data.get("success") and status == "success":
            return await self._credit(rec, data)
        if status in ("failed", "reversed", "abandoned"):
            await self._db[TOPUPS].update_one({"_id": reference, "status": "pending"}, {"$set": {"status": "failed", "squad_response": data}})
            return {"status": "failed"}
        return {"status": "pending"}

    async def catch_up(self, business_id: str) -> None:
        """Ask Squad about this business's recent top-ups that are still waiting, so a paid one is credited even
        when neither the return page nor the webhook confirmed it. Never raises: the balance is shown either way."""
        now = utcnow()
        recent = self._db[TOPUPS].find({"business_id": business_id, "status": "pending",
                                        "created_at": {"$gte": now - CATCH_UP_WITHIN}}).sort("created_at", -1).limit(CATCH_UP_MOST)
        for rec in await recent.to_list(CATCH_UP_MOST):
            last = rec.get("checked_at")
            if last and now.replace(tzinfo=None) - last.replace(tzinfo=None) < CATCH_UP_EVERY:
                continue
            await self._db[TOPUPS].update_one({"_id": rec["_id"]}, {"$set": {"checked_at": now}})
            try:
                await self.confirm(rec["_id"], business_id=business_id)
            except Exception as e:  # noqa: BLE001 - a slow or broken Squad must not hide the balance
                print(f"[delivery] couldn't check top-up {rec['_id']}: {e!r}")

    async def handle_webhook(self, payload: dict) -> dict:
        """Called by the shared Squad webhook once it has checked the signature."""
        reference = payload.get("TransactionRef") or payload.get("transaction_ref")
        body = payload.get("Body", payload)
        rec = await self._db[TOPUPS].find_one({"_id": reference}) if reference else None
        if not rec:
            return {"status": "ignored", "reason": "unknown reference"}
        if rec["status"] == "completed":
            return {"status": "completed"}
        if str(body.get("transaction_status", "")).lower() == "success":
            return await self._credit(rec, payload)
        return {"status": "pending"}

    async def _credit(self, rec: dict, squad_response: dict) -> dict:
        now = await balance.credit(self._db, rec["business_id"], rec["amount"], "topup", rec["_id"])
        await self._db[TOPUPS].update_one({"_id": rec["_id"]}, {"$set": {"status": "completed", "completed_at": utcnow(),
                                                                          "squad_response": squad_response}})
        return {"status": "completed", "balance": now}
