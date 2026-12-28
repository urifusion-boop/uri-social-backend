"""What the checkout needs from a payment company. Squad is the first; Paystack plugs in the same way."""
from __future__ import annotations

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


class Provider(Protocol):
    name: str
    test: bool

    async def start(self, ask: Ask) -> Offer: ...
    async def verify(self, attempt: dict) -> Verdict: ...
    async def untouched(self, attempt: dict) -> bool: ...
    async def add_payee(self, shop: str, bank_code: str, bank_name: str, account_number: str, account_name: str) -> str: ...
    async def pretend(self, account_number: str, amount: int, page: bool = False) -> None: ...
