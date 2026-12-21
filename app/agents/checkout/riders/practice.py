"""A pretend rider for staging: it is booked, comes, collects and delivers without a real one ever moving.

Prices are Chowdeck's own when staging holds a key (asking for a price books nothing), made up otherwise.
Words in the delivery address act out what can go wrong:
  "no cover": nobody delivers there.   "price up": it costs more by the time the rider is sent.
  "no rider": the booking is refused.  "rider cancels": the rider drops out on the way to the shop."""
from __future__ import annotations

import asyncio
import os
import time
import zlib
from typing import Any, Optional

from app.core.config import settings

from .base import CANCELLED, COMING, DELIVERED, FINDING, OUT, NotCovered, Place, Quote, RiderError, Trip
from .chowdeck import Chowdeck

KEY_PARAM = "/uri/social-backend/dev/CHOWDECK_RELAY_KEY"
_KEY: dict[str, Any] = {"value": "", "at": 0.0}
_KEY_TTL = 600
STEPS = (FINDING, COMING, OUT, DELIVERED)


def _read_key() -> str:
    import boto3
    client = boto3.client("ssm", region_name=os.environ.get("AWS_REGION") or "eu-west-1")
    return ((client.get_parameter(Name=KEY_PARAM, WithDecryption=True).get("Parameter") or {}).get("Value") or "").strip()


async def _price_key() -> str:
    direct = (settings.CHOWDECK_RELAY_KEY or "").strip().strip("'\"")
    if direct:
        return direct
    if _KEY["at"] and time.monotonic() - _KEY["at"] < _KEY_TTL:
        return _KEY["value"]
    try:
        value = await asyncio.get_running_loop().run_in_executor(None, _read_key)
    except Exception as e:                        # not stored yet: prices are made up
        if "ParameterNotFound" not in type(e).__name__ + str(e):
            print(f"[Riders] Chowdeck key not readable: {type(e).__name__}", flush=True)
        value = ""
    _KEY.update(value=value, at=time.monotonic())
    return value


async def current() -> Optional["Practice"]:
    """Staging only. Real riders need each shop's own Chowdeck account, which isn't built yet."""
    if os.getenv("APP_ENV", "").lower() not in ("development", "dev"):
        return None
    key = await _price_key()
    return Practice(Chowdeck(key) if key else None)


class Practice:
    name = "Chowdeck"
    test = True

    def __init__(self, prices: Optional[Chowdeck] = None):
        self._prices, self.real_prices = prices, prices is not None

    async def quote(self, start: str, end: str) -> Quote:
        if "no cover" in end.lower():
            raise NotCovered("practice")
        if self._prices:
            return await self._prices.quote(start, end)
        return Quote(1, 150_000 + zlib.crc32(end.lower().encode()) % 21 * 10_000)

    async def book(self, quote: Quote, start: Place, end: Place, reference: str, note: str, code: str) -> Trip:
        if "no rider" in end.address.lower():
            raise RiderError("No Chowdeck rider is free right now. Try again, or use your own rider.")
        return Trip(FINDING, code=code)

    async def look(self, rider: dict) -> Trip:
        step = min(rider.get("practice_step", 0), len(STEPS) - 1)
        if step and rider.get("practice_cancels"):
            return Trip(CANCELLED)
        return Trip(STEPS[step], "Musa (practice rider)", "08000000000") if step else Trip(FINDING)

    async def stop(self, rider: dict, reason: str) -> None:
        if rider.get("practice_step", 0) >= STEPS.index(OUT):
            raise RiderError("Chowdeck can't cancel this rider any more.")
