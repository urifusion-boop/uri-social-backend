"""What a delivery company has to be able to do for us, whichever one it is."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

# Where a booked rider has got to, in order. UNSURE: the company didn't answer, so a rider may or may not be booked.
BOOKING, UNSURE, FINDING, COMING, OUT, DELIVERED = "booking", "unsure", "finding", "coming", "out", "delivered"
CANCELLED = "cancelled"                       # by the company or the rider
STOPPED = "stopped"                           # by the shop
FAILED = "failed"                             # never booked
PRICE = "price"                               # not booked: it costs more than the customer paid, so the shop is asked first
LIVE = (BOOKING, UNSURE, FINDING, COMING, OUT)
RANK = {s: i for i, s in enumerate((BOOKING, UNSURE, FINDING, COMING, OUT, DELIVERED))}


class RiderError(Exception):
    """The company said no. The message is for the shop, and nothing was booked or changed."""


class NotCovered(RiderError):
    pass


class NotFound(RiderError):
    pass


class NoAnswer(Exception):
    """Nothing came back, so what we asked for may still have happened."""


@dataclass
class Place:
    name: str
    phone: str
    address: str


@dataclass
class Quote:
    id: int
    fee: int                                  # kobo


@dataclass
class Trip:
    state: str
    name: str = ""
    phone: str = ""
    track: str = ""
    code: str = ""


class Courier(Protocol):
    name: str
    test: bool
    real_prices: bool

    async def quote(self, start: str, end: str) -> Quote: ...
    async def book(self, quote: Quote, start: Place, end: Place, reference: str, note: str, code: str) -> Trip: ...
    async def look(self, rider: dict) -> Trip: ...
    async def stop(self, rider: dict, reason: str) -> None: ...
