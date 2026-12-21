"""Chowdeck Relay (chowdeck-api.readme.io). Money is in kobo and addresses go as plain text.

Chowdeck documents no test mode: every booking made here sends a real rider and spends the wallet behind the
key. So nothing calls `book` with a real key yet; see practice.py."""
from __future__ import annotations

import re
from typing import Any, Optional

import httpx

from .base import CANCELLED, COMING, DELIVERED, FINDING, OUT, NoAnswer, NotCovered, NotFound, Place, Quote, RiderError, Trip

URL = "https://api.relay.chowdeck.com"
# Their guide and their webhook page name the same moments differently, so both are read.
STATES = {"preparing": FINDING, "accepted": FINDING, "awaiting_pickup": COMING, "in_transit": OUT, "picked": OUT, "arrived": OUT,
          "success": DELIVERED, "completed": DELIVERED, "rejected": CANCELLED, "cancelled": CANCELLED}


def _words(message: str) -> RiderError:
    low = message.lower()
    if "insufficient" in low:
        return RiderError("Your Chowdeck balance is too low for this rider. Top it up, or use your own rider.")
    if "expired" in low:
        return RiderError("The price ran out before the rider was booked. Try again.")
    return RiderError(f"Chowdeck said no: {message[:140]}" if message else "Chowdeck couldn't do that.")


class Chowdeck:
    name = "Chowdeck"
    test = False
    real_prices = True

    def __init__(self, key: str, transport: Optional[httpx.AsyncBaseTransport] = None):
        self._key, self._transport = key, transport

    async def _call(self, method: str, path: str, body: Optional[dict] = None, timeout: float = 20) -> tuple[int, dict, str]:
        try:
            async with httpx.AsyncClient(base_url=URL, timeout=timeout, transport=self._transport) as client:
                res = await client.request(method, path, json=body, headers={"Authorization": f"Bearer {self._key}"})
            data = res.json()
        except (httpx.HTTPError, ValueError) as e:
            raise NoAnswer(f"{path}: {type(e).__name__}") from e
        data = data if isinstance(data, dict) else {}
        if res.status_code >= 500:
            raise NoAnswer(f"{path}: {res.status_code}")
        ok = res.status_code < 300 and data.get("status") == "success"
        return (200 if ok else max(res.status_code, 400)), data.get("data") if isinstance(data.get("data"), dict) else {}, str(data.get("message") or "")

    async def quote(self, start: str, end: str) -> Quote:
        status, data, said = await self._call("POST", "/relay/delivery/fee", {"source_address_string": start, "destination_address_string": end}, 10)
        if status in (401, 403, 429):         # our account's problem, not the address
            raise NoAnswer(f"fee: {status} {said[:100]}")
        if status != 200:
            raise NotCovered(said[:200])
        fee, ref = data.get("total_amount"), data.get("id")
        if not all(isinstance(x, int) and not isinstance(x, bool) and x > 0 for x in (fee, ref)):
            raise NoAnswer("fee: no price in the answer")
        return Quote(ref, fee)

    async def book(self, quote: Quote, start: Place, end: Place, reference: str, note: str, code: str) -> Trip:
        contact = lambda p: {"name": p.name, "phone": p.phone, "country_code": "NG"}
        status, data, said = await self._call("POST", "/relay/delivery", {
            "fee_id": quote.id, "reference": reference, "item_type": "package", "user_action": "sending",
            "source_contact": contact(start), "destination_contact": contact(end), "delivery_pin": int(code),
            **({"customer_delivery_note": note[:200]} if note else {})})
        if "duplicate" in said.lower():       # it has this one already, so it is booked
            raise NoAnswer("booked before")
        if status != 200:
            raise _words(said)
        # The code only means something if Chowdeck took it.
        return Trip(STATES.get(str(data.get("status")), FINDING), track=_link(data), code=code if str(data.get("delivery_pin")) == code else "")

    async def look(self, rider: dict) -> Trip:
        status, data, said = await self._call("GET", f"/relay/delivery/{rider['reference']}", timeout=8)
        if status != 200:
            if "not found" in said.lower():
                raise NotFound(said)
            raise NoAnswer(f"look: {status} {said[:100]}")
        if str(data.get("reference") or "") != rider["reference"]:
            raise NoAnswer("look: answered for another delivery")
        # A word we don't know changes nothing. Chowdeck doesn't document what is inside "driver".
        who = data.get("driver") if isinstance(data.get("driver"), dict) else {}
        name = str(who.get("name") or " ".join(str(who.get(k) or "") for k in ("first_name", "last_name"))).strip()
        return Trip(STATES.get(str(data.get("status")), ""), name[:80], re.sub(r"[^\d+]", "", str(who.get("phone") or ""))[:20], _link(data))

    async def stop(self, rider: dict, reason: str) -> None:
        status, _, said = await self._call("POST", f"/relay/delivery/{rider['reference']}/cancel", {"reason": reason[:200] or "Order cancelled"})
        if status != 200:
            raise RiderError("Chowdeck can't cancel this rider any more." if "cannot" in said.lower() or "can't" in said.lower() else str(_words(said)))


def _link(data: dict[str, Any]) -> str:
    url = str(data.get("tracking_url") or "")
    return url if re.match(r"https://([\w-]+\.)*chowdeck\.com/", url) else ""
