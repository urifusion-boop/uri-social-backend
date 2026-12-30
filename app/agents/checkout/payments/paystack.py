"""Paystack (paystack.com): test money with an sk_test_ key, real money with an sk_live_ key.

Paystack splits the money at the bank. Each shop has a Paystack sub-account tied to its own bank account,
and every payment settles the goods money straight there. Uri's cut (its 2% of the items) is taken off the
same payment as a flat `transaction_charge` and lands in Uri's own Paystack account at the same moment. So
unlike Squad, nothing has to be gathered into one place and squared up later: the fee is already where it
belongs the instant the customer pays. The checkout records that split as `online.fee_taken`, which the Uri
fee ledger reads, so a shop is never billed again for a fee Paystack already moved.

Card, transfer and USSD all open Paystack's own page, so card details never reach us."""
from __future__ import annotations

from datetime import timedelta
import os
import re
from typing import Optional

import httpx

from app.agents.catalog.models import utcnow
from app.core.config import settings

from .base import ANY, CARD, FAILED, PAID, TRANSFER, USSD, WAITING, Ask, Offer, PaymentError, Verdict

URL = "https://api.paystack.co"           # one host for both modes; the key decides test or live
# Our method names to Paystack's channel names. ANY lets its page offer everything.
CHANNELS = {CARD: "card", TRANSFER: "bank_transfer", USSD: "ussd"}
ALL_CHANNELS = ("card", "bank", "bank_transfer", "ussd")


async def current() -> Optional["Paystack"]:
    """Staging takes test money only, production real money only: the key's own prefix decides, so a test key
    can never mark a live order paid and a live key is never used by mistake on staging."""
    key = (settings.PAYSTACK_SECRET_KEY or "").strip().strip("'\"")
    if not key:
        return None
    staging = os.getenv("APP_ENV", "").lower() in ("development", "dev")
    if staging and not key.startswith("sk_test_"):
        return None
    if not staging and not key.startswith("sk_live_"):
        return None
    return Paystack(key, live=key.startswith("sk_live_"))


class Paystack:
    name = "paystack"
    splits = True
    FEE = {"bp": 150, "most": 200_000, "flat": 10_000, "flat_from": 250_000}   # 1.5% + N100 (waived under N2,500), capped at N2,000

    def __init__(self, key: str, transport: Optional[httpx.AsyncBaseTransport] = None, live: bool = False):
        self._key, self._transport, self._live = key, transport, live

    @property
    def test(self) -> bool:
        return not self._live

    async def _call(self, method: str, path: str, body: Optional[dict] = None, timeout: float = 20) -> tuple[int, dict]:
        try:
            async with httpx.AsyncClient(base_url=URL, timeout=timeout, transport=self._transport) as client:
                res = await client.request(method, path, json=body, headers={"Authorization": f"Bearer {self._key}"})
            data = res.json()
        except (httpx.HTTPError, ValueError) as e:
            raise PaymentError(f"{path}: {type(e).__name__}") from e
        return res.status_code, data if isinstance(data, dict) else {}

    async def _ok(self, method: str, path: str, body: Optional[dict] = None, timeout: float = 20) -> dict:
        status, data = await self._call(method, path, body, timeout)
        if status not in (200, 201) or not data.get("status"):
            raise PaymentError(f"{path}: {status} {str(data.get('message'))[:200]}")
        return data.get("data") if isinstance(data.get("data"), dict) else {}

    # ── asking for the money ─────────────────────────────────────────────────

    async def start(self, ask: Ask) -> Offer:
        channels = list(ALL_CHANNELS) if ask.method == ANY else [CHANNELS.get(ask.method, "card")]
        body: dict = {
            "email": ask.email, "amount": ask.amount, "currency": ask.currency, "reference": ask.reference,
            "channels": channels, **({"callback_url": ask.return_url} if ask.return_url else {})}
        if ask.payee:                             # the shop's sub-account: its goods money settles straight there
            body["subaccount"] = ask.payee
            body["bearer"] = "subaccount"         # the shop carries Paystack's own fee, as the price was worked out to cover
            if ask.split > 0:                     # Uri's cut off the top, into Uri's main account
                body["transaction_charge"] = ask.split
        try:
            data = await self._ok("POST", "/transaction/initialize", body)
        except PaymentError as e:
            # The customer asked for one way to pay (say card) but the account can't process that
            # channel right now — Paystack answers "No active channel to process transaction". Don't
            # dead-end them: drop the single-channel limit and open the page with every way that IS
            # live (transfer, USSD, …), so they still get a working page. The preferred channel comes
            # back on its own the moment the account can process it.
            if ask.method != ANY and "no active channel" in str(e).lower() and "channels" in body:
                body.pop("channels", None)
                data = await self._ok("POST", "/transaction/initialize", body)
            else:
                raise
        url = str(data.get("authorization_url") or "")
        if not url.startswith("https://"):
            raise PaymentError("/transaction/initialize: no authorization_url")
        return Offer(url=url, expires_at=utcnow() + timedelta(minutes=ask.minutes))

    # ── did it arrive ────────────────────────────────────────────────────────

    async def verify(self, attempt: dict) -> Verdict:
        status, data = await self._call("GET", f"/transaction/verify/{attempt['reference']}", timeout=8)
        got = data.get("data") if isinstance(data.get("data"), dict) else {}
        said = str(got.get("status") or "").lower()
        if status == 200 and data.get("status") and said == "success":
            if str(got.get("reference") or "") != attempt["reference"]:
                raise PaymentError("verify answered for another payment")
            try:
                amount = int(round(float(got["amount"])))
            except (KeyError, TypeError, ValueError) as e:
                raise PaymentError("verify gave no amount") from e
            currency = str(got.get("currency") or attempt.get("currency") or "NGN").upper()
            # What this payment already sent to Uri is exactly the charge we asked Paystack to split off: the
            # transaction_charge start() set to the commission plus the delivery fee. flow.start recorded the
            # two parts on the attempt, so sum them to get the whole amount that landed in Uri's account.
            split = int(attempt["online"].get("split") or 0) + int(attempt["online"].get("delivery") or 0)
            return Verdict(PAID, amount, currency, fee=_fee(got), split=split)
        # A slow bank, an unopened page or an error is not a failure: only Paystack's own word is.
        return Verdict(FAILED if said in ("failed", "reversed") else WAITING)

    async def untouched(self, attempt: dict) -> bool:
        """True when nobody has started paying on this page yet: Paystack says abandoned, and names no card or
        bank on it. Anything else, or no clear answer, is False, so the page is kept."""
        try:
            status, data = await self._call("GET", f"/transaction/verify/{attempt['reference']}", timeout=8)
        except PaymentError:
            return False
        got = data.get("data") if isinstance(data.get("data"), dict) else {}
        return (status == 200 and bool(data.get("status")) and str(got.get("reference") or "") == attempt["reference"]
                and str(got.get("status") or "").lower() == "abandoned" and not got.get("authorization"))

    # ── the business's own account ───────────────────────────────────────────

    async def _existing_subaccount(self, account_number: str) -> str:
        """A sub-account already made for this exact bank account, if one exists. A slow or lost response can
        leave a sub-account created at Paystack even when the attempt looked like it failed; reusing it stops
        retries from piling up duplicates and lets a shop whose linking "failed" before link on the next try."""
        number = re.sub(r"\s", "", account_number or "")
        if not number:
            return ""
        page = 1
        while page <= 20:
            status, data = await self._call("GET", f"/subaccount?perPage=100&page={page}")
            if status != 200 or not data.get("status"):
                return ""                         # can't list: fall through and let add_payee try to create
            rows = data.get("data") or []
            for row in rows:
                if re.sub(r"\s", "", str(row.get("account_number") or "")) == number:
                    return str(row.get("subaccount_code") or "")
            pages = int((data.get("meta") or {}).get("pageCount") or page)
            if len(rows) < 100 or page >= pages:
                break
            page += 1
        return ""

    async def add_payee(self, shop: str, bank_code: str, bank_name: str, account_number: str, account_name: str) -> str:
        """A Paystack sub-account for this shop. Paystack resolves the bank account itself, so a wrong number
        is refused here. percentage_charge is 0: Uri's cut is set per payment instead, so a refund lowers it.
        A sub-account already made for this account is reused, so a retry after a timeout never makes a duplicate."""
        found = await self._existing_subaccount(account_number)
        if found:
            return found
        data = await self._ok("POST", "/subaccount", {
            "business_name": shop or account_name, "settlement_bank": bank_code,
            "account_number": account_number, "percentage_charge": 0})
        payee = str(data.get("subaccount_code") or "")
        if not payee:
            raise PaymentError("/subaccount: no subaccount_code")
        return payee

    async def resolve(self, bank_code: str, account_number: str) -> str:
        """Paystack looks the real account name up from the number. Raises PaymentError (not_found) when the
        number doesn't belong to a live account at that bank, so the screen can say so plainly."""
        status, data = await self._call(
            "GET", f"/bank/resolve?account_number={account_number}&bank_code={bank_code}", timeout=12)
        if status == 200 and data.get("status"):
            name = str((data.get("data") or {}).get("account_name") or "").strip()
            if name:
                return name
        raise PaymentError("not_found")

    def owns_payee(self, payee: str) -> bool:
        """Paystack sub-account codes are "ACCT_...". Anything else (e.g. a Squad account_id left over from
        before the switch) isn't ours, so the background re-link makes the shop a Paystack sub-account."""
        return str(payee or "").startswith("ACCT_")

    async def pretend(self, account_number: str, amount: int, page: bool = False) -> None:
        """Paystack's test mode has no way to fake a transfer from here; testers use a test card on the page."""
        raise PaymentError("Paystack test mode has no simulated transfer. Pay with a test card on the page.")


def _fee(got: dict) -> Optional[int]:
    """What Paystack kept on a payment, in kobo (`fees`). None when it didn't say."""
    try:
        fee = int(round(float(str(got["fees"]).replace(",", ""))))
        return fee if fee >= 0 else None
    except (KeyError, TypeError, ValueError):
        return None
