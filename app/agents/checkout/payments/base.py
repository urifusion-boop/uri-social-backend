"""What the checkout needs from a payment company, and nothing about any one of them.

Each company lives in its own file (squad.py, paystack.py) and implements `Provider` here. The rest of the
checkout only ever talks to this interface, so the one place that names a company is the selector in
accounts.provider(). Removing a company is deleting its file and its line there."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, Protocol

CARD, TRANSFER, USSD = "card", "transfer", "ussd"
METHODS = (CARD, TRANSFER, USSD)
ANY = "any"              # the payment company's page offers all of them

PAID, FAILED, WAITING, RETURNED = "paid", "failed", "waiting", "returned"


class PaymentError(Exception):
    """The payment company said no, or didn't answer. `detail` is for the logs, never for the customer."""


@dataclass
class Ask:
    """One attempt to collect one amount, in minor units."""
    reference: str
    amount: int
    currency: str
    method: str
    email: str
    name: str = ""
    return_url: str = ""
    payee: str = ""          # the business's own account with the payment company: the money settles there
    split: int = 0           # kobo of this amount to route to Uri's own account instead of the business's; splitting providers only
    minutes: int = 30


@dataclass
class Offer:
    """How the customer pays: a page to open, or an account number to send to."""
    url: str = ""
    account: dict = field(default_factory=dict)          # bank_name, account_name, account_number
    expires_at: Optional[datetime] = None


@dataclass
class Verdict:
    state: str
    amount: int = 0
    currency: str = ""
    fee: Optional[int] = None       # what the payment company kept, in minor units; None when it didn't say
    split: Optional[int] = None     # kobo this payment already sent straight to Uri's account; None when the provider doesn't split


class Provider(Protocol):
    name: str
    test: bool
    splits: bool            # True when the provider sends Uri's cut straight to Uri's own account at the time of payment
    FEE: dict               # this company's own charge on a payment, as a fee shape (see cost()); its pricing, in its file

    async def start(self, ask: Ask) -> Offer: ...
    async def verify(self, attempt: dict) -> Verdict: ...
    async def untouched(self, attempt: dict) -> bool: ...
    async def add_payee(self, shop: str, bank_code: str, bank_name: str, account_number: str, account_name: str) -> str: ...
    async def pretend(self, account_number: str, amount: int, page: bool = False) -> None: ...

    async def resolve(self, bank_code: str, account_number: str) -> str:
        """The real name on this bank account, looked up from the account number. "" when this company can't
        look names up, so the person types the name themselves. Raises PaymentError when the company could look
        up but the number is wrong, so the screen can say the account wasn't found."""
        return ""

    def owns_payee(self, payee: str) -> bool:
        """True when this payee code was created by THIS company. After an environment is switched from one
        company to another, a shop still carries the old company's code; the background re-link uses this to
        spot the stale ones and make each shop a fresh sub-account with the new company, so nobody re-saves."""
        return True


def cost(total: int, shape: Optional[dict]) -> int:
    """What a payment company charges on a payment of `total`, in kobo, from its fee shape:
    a rate in basis points, an optional flat amount added once the payment reaches `flat_from`, and a cap.
    One shape fits every company so far (a plain percentage is just flat 0), and the checkout never needs to
    know which company it is. An empty shape means no charge."""
    shape = shape or {}
    bp, most = int(shape.get("bp", 0)), int(shape.get("most", 0))
    flat = int(shape.get("flat", 0)) if total >= int(shape.get("flat_from", 0)) else 0
    fee = math.ceil(total * bp / 10_000) + flat
    return min(fee, most) if most else fee


def expired(at: Optional[datetime], now: datetime) -> bool:
    return at is None or at.replace(tzinfo=None) <= now.replace(tzinfo=None)
