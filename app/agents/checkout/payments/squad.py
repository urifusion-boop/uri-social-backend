"""Squad (squadco.com): test money on staging, real money on production with the live key the rest of Uri already uses.

Card and USSD open Squad's own page, so card details never reach us. A transfer gets a one-time account
number for the exact amount; where Squad hasn't switched that on for our account, its page shows one instead."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import os
import time
from datetime import timedelta
from typing import Any, Optional

import httpx

from app.agents.catalog.models import utcnow
from app.core.config import settings

from .base import ANY, FAILED, METHODS, PAID, RETURNED, TRANSFER, WAITING, Ask, Offer, PaymentError, Verdict

TEST_URL = "https://sandbox-api-d.squadco.com"
LIVE_URL = "https://api-d.squadco.com"
KEY_PARAM = "/uri/social-backend/dev/SQUAD_SANDBOX_SECRET_KEY"
_KEY: dict[str, Any] = {"value": "", "at": 0.0}
_KEY_TTL = 600


def _read_key() -> str:
    import boto3
    client = boto3.client("ssm", region_name=os.environ.get("AWS_REGION") or "eu-west-1")
    return ((client.get_parameter(Name=KEY_PARAM, WithDecryption=True).get("Parameter") or {}).get("Value") or "").strip()


async def _test_key() -> str:
    direct = (settings.SQUAD_SANDBOX_SECRET_KEY or "").strip().strip("'\"")
    if direct:
        return direct
    if _KEY["at"] and time.monotonic() - _KEY["at"] < _KEY_TTL:
        return _KEY["value"]
    try:
        value = await asyncio.get_running_loop().run_in_executor(None, _read_key)
    except Exception as e:                        # not stored yet: online payments simply stay off
        if "ParameterNotFound" not in type(e).__name__ + str(e):
            print(f"[Checkout] Squad test key not readable: {type(e).__name__}", flush=True)
        value = ""
    _KEY.update(value=value, at=time.monotonic())
    return value


async def current() -> Optional["Squad"]:
    """Staging takes test money only, production real money only: a test key never marks a live order paid and a
    live key is never used on staging."""
    if os.getenv("APP_ENV", "").lower() in ("development", "dev"):
        key = await _test_key()
        return Squad(key) if key.startswith("sandbox_") else None
    key = (settings.SQUAD_LIVE_SECRET_KEY or "").strip().strip("'\"")
    return Squad(key, live=True) if key and not key.startswith("sandbox_") else None


class Squad:
    name = "squad"
    splits = False          # Squad sends the whole payment to the shop; Uri's cut is billed afterwards through the fee ledger
    FEE = {"bp": 120, "most": 150_000, "flat": 0, "flat_from": 0}      # 1.2% of what is paid, capped at N1,500 (squadco.com/pricing)

    def __init__(self, key: str, transport: Optional[httpx.AsyncBaseTransport] = None, live: bool = False):
        self._key, self._transport = key, transport
        self._url = LIVE_URL if live else TEST_URL

    @property
    def test(self) -> bool:
        return self._url == TEST_URL

    async def _call(self, method: str, path: str, body: Optional[dict] = None, timeout: float = 20) -> tuple[int, dict]:
        try:
            async with httpx.AsyncClient(base_url=self._url, timeout=timeout, transport=self._transport) as client:
                res = await client.request(method, path, json=body, headers={"Authorization": f"Bearer {self._key}"})
            data = res.json()
        except (httpx.HTTPError, ValueError) as e:
            raise PaymentError(f"{path}: {type(e).__name__}") from e
        return res.status_code, data if isinstance(data, dict) else {}

    async def _post(self, path: str, body: dict) -> dict:
        status, data = await self._call("POST", path, body)
        if status != 200 or not data.get("success"):
            raise PaymentError(f"{path}: {status} {str(data.get('message'))[:200]}")
        return data.get("data") if isinstance(data.get("data"), dict) else {}

    # ── asking for the money ─────────────────────────────────────────────────

    async def start(self, ask: Ask) -> Offer:
        if ask.method == TRANSFER:
            try:
                return await self._account(ask)
            except PaymentError as e:
                print(f"[Checkout] no one-time account for {ask.reference}, using Squad's page: {e}", flush=True)
            # Squad's page refuses bank transfer on its own ("invalid transaction type", staging 23 Dec 2026, when its
            # test system couldn't make the one-time account): offer every way there, so the customer can still pay.
            return await self._page(replace(ask, method=ANY))
        return await self._page(ask)

    async def _page(self, ask: Ask) -> Offer:
        data = await self._post("/transaction/initiate", {
            "email": ask.email, "amount": ask.amount, "currency": ask.currency, "initiate_type": "inline",
            "transaction_ref": ask.reference, "payment_channels": list(METHODS) if ask.method == ANY else [ask.method], "pass_charge": False,
            **({"customer_name": ask.name} if ask.name else {}), **({"callback_url": ask.return_url} if ask.return_url else {}),
            **({"sub_merchant_id": ask.payee} if ask.payee else {})})
        url = str(data.get("checkout_url") or "")
        if not url.startswith("https://"):
            raise PaymentError("/transaction/initiate: no checkout_url")
        return Offer(url=url, expires_at=utcnow() + timedelta(minutes=ask.minutes))

    async def _account(self, ask: Ask) -> Offer:
        body = {"amount": ask.amount, "duration": ask.minutes * 60, "email": ask.email, "transaction_ref": ask.reference}
        path = "/virtual-account/initiate-dynamic-virtual-account"
        try:
            data = await self._post(path, body)
        except PaymentError:                      # every account in the pool is in use: add one and ask again
            await self._post("/virtual-account/create-dynamic-virtual-account", {})
            data = await self._post(path, body)
        number = str(data.get("account_number") or "")
        if not (number.isdigit() and len(number) == 10):
            raise PaymentError(f"{path}: no account number")
        # The customer is told an exact amount, so Squad must be expecting that same one.
        try:
            expected = round(float(str(data.get("expected_amount")).replace(",", "")) * 100)
        except ValueError:
            expected = -1
        if expected != ask.amount:
            raise PaymentError(f"{path}: Squad expects {data.get('expected_amount')}, we asked for {ask.amount} kobo")
        return Offer(account={"bank_name": str(data.get("bank") or "GTBank"), "account_name": str(data.get("account_name") or ""),
                              "account_number": number}, expires_at=utcnow() + timedelta(minutes=ask.minutes))

    # ── did it arrive ────────────────────────────────────────────────────────

    async def verify(self, attempt: dict) -> Verdict:
        return await (self._verify_account(attempt) if attempt["online"].get("account") else self._verify_page(attempt))

    async def _verify_page(self, attempt: dict) -> Verdict:
        status, data = await self._call("GET", f"/transaction/verify/{attempt['reference']}", timeout=8)
        got = data.get("data") if isinstance(data.get("data"), dict) else {}
        said = str(got.get("transaction_status") or "").lower()
        if status == 200 and said == "success":
            if str(got.get("transaction_ref") or "") != attempt["reference"]:
                raise PaymentError("verify answered for another payment")
            try:
                amount = int(round(float(got["transaction_amount"])))
            except (KeyError, TypeError, ValueError) as e:
                raise PaymentError("verify gave no amount") from e
            return Verdict(PAID, amount, str(got.get("transaction_currency_id") or "NGN").upper(), kept(got, amount))
        # A slow bank, an unopened page or an error is not a failure: only Squad's own word is.
        return Verdict(FAILED if said in ("failed", "reversed") else WAITING)

    async def untouched(self, attempt: dict) -> bool:
        """True when nobody has started paying on this payment page: Squad says pending or abandoned (seen on a dead
        page, 23 Dec 2026) and names no way of paying ("transaction_type": "none"). Anything else, or no clear answer, is False, so the page is kept."""
        if attempt["online"].get("account"):
            return False
        try:
            status, data = await self._call("GET", f"/transaction/verify/{attempt['reference']}", timeout=8)
        except PaymentError:
            return False
        got = data.get("data") if isinstance(data.get("data"), dict) else {}
        return (status == 200 and str(got.get("transaction_ref") or "") == attempt["reference"]
                and str(got.get("transaction_status") or "").lower() in ("pending", "abandoned")
                and str(got.get("transaction_type") or "none").lower() in ("", "none"))

    async def _verify_account(self, attempt: dict) -> Verdict:
        status, data = await self._call("GET", f"/virtual-account/get-dynamic-virtual-account-transactions/{attempt['reference']}", timeout=8)
        inner = data.get("data") if isinstance(data.get("data"), dict) else data
        rows = inner.get("rows") if status == 200 and isinstance(inner.get("rows"), list) else []
        said = {str(r.get("transaction_status") or "").upper() for r in rows
                if isinstance(r, dict) and str(r.get("transaction_reference") or attempt["reference"]) == attempt["reference"]}
        if "SUCCESS" in said:                     # Squad only says this when the exact amount came in on time
            row = next((r for r in rows if isinstance(r, dict) and str(r.get("transaction_status") or "").upper() == "SUCCESS"), {})
            return Verdict(PAID, attempt["amount"], attempt["currency"], kept(row, attempt["amount"]))
        return Verdict(RETURNED if said & {"MISMATCH", "EXPIRED"} else WAITING)

    # ── the business's own account ───────────────────────────────────────────

    async def add_payee(self, shop: str, bank_code: str, bank_name: str, account_number: str, account_name: str) -> str:
        data = await self._post("/merchant/create-sub-users", {
            "display_name": shop, "account_name": account_name, "account_number": account_number, "bank_code": bank_code, "bank": bank_name})
        payee = str(data.get("account_id") or "")
        if not payee:
            raise PaymentError("create-sub-users: no account_id")
        return payee

    def owns_payee(self, payee: str) -> bool:
        """A Squad sub-user id (account_id) is anything that isn't empty and isn't a Paystack "ACCT_..." code
        left over from before a switch. Empty counts as not ours, so the background re-link makes one."""
        return bool(payee) and not str(payee).startswith("ACCT_")

    async def resolve(self, bank_code: str, account_number: str) -> str:
        """Squad links the account when the sub-user is created, not before, so it can't give the name back to
        the screen as the number is typed. Returns "" so the person types the name themselves."""
        return ""

    async def pretend(self, account_number: str, amount: int, page: bool = False) -> None:
        """Test mode's stand-in for a bank app. Squad takes this amount in naira. A number from Squad's own page is
        not one of our one-time accounts, so it goes without "dva" (staging 24 Dec 2026: with it, "Virtual account not found")."""
        if not self.test:
            raise PaymentError("no test bank with real money")
        await self._post("/virtual-account/simulate/payment",
                         {"virtual_account_number": account_number, "amount": f"{amount / 100:.2f}".removesuffix(".00"), **({} if page else {"dva": True})})


def kept(got: dict, amount: int) -> Optional[int]:
    """Squad's fee on a payment, in kobo. Its `fee` is in naira but `merchant_amount` is in kobo like the amount
    (seen in the sandbox, Dec 2026), so the gap between the two amounts is the safer reading."""
    try:
        left = round(float(str(got["merchant_amount"]).replace(",", "")))
        if 0 <= amount - left <= amount:
            return amount - left
    except (KeyError, TypeError, ValueError):
        pass
    try:
        fee = round(float(str(got["fee"]).replace(",", "")) * 100)
        return fee if 0 <= fee <= amount else None
    except (KeyError, TypeError, ValueError):
        return None
