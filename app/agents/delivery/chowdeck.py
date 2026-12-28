"""Chowdeck Relay client: price a route, book a rider, track it, cancel it.

Addresses go as plain strings, so no geocoding on our side. Amounts are kobo. Chowdeck has no documented
sandbox, so every call here is a real call against Uri's Relay account."""
from __future__ import annotations

import re
from typing import Optional

import httpx

from .models import DeliveryError

DEFAULT_BASE_URL = "https://api.chowdeck.com"


class ChowdeckError(Exception):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


def local_phone(raw: str) -> str:
    """Chowdeck wants an 11-digit Nigerian number (0801...), sent with country_code "NG"."""
    digits = re.sub(r"\D", "", raw or "")
    if digits.startswith("234") and len(digits) == 13:
        digits = "0" + digits[3:]
    elif len(digits) == 10 and not digits.startswith("0"):
        digits = "0" + digits
    if len(digits) != 11 or not digits.startswith("0"):
        raise DeliveryError("That phone number doesn't look like a Nigerian number.", 400, "bad_phone")
    return digits


def _contact(c: dict) -> dict:
    # ISO 3166-1 alpha-2, as Relay's create-delivery schema asks; "+234" is refused as "Invalid phone number".
    return {"name": c["name"], "phone": c["phone"], "country_code": "NG"}


class RelayClient:
    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL, transport: Optional[httpx.AsyncBaseTransport] = None,
                 timeout: float = 30.0):
        self._key, self._base, self._transport, self._timeout = api_key, base_url.rstrip("/"), transport, timeout

    async def _call(self, method: str, path: str, body: Optional[dict] = None) -> dict:
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=self._timeout) as client:
                resp = await client.request(method, f"{self._base}{path}", json=body,
                                            headers={"Authorization": f"Bearer {self._key}", "Accept": "application/json"})
        except httpx.HTTPError as e:
            raise ChowdeckError(f"Couldn't reach Chowdeck: {e}", 0) from e
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code >= 400 or str(data.get("status", "success")).lower() not in ("success", "true"):
            raise ChowdeckError(str(data.get("message") or f"Chowdeck answered {resp.status_code}"), resp.status_code)
        return data.get("data") or {}

    async def quote(self, pickup: str, dropoff: str) -> dict:
        data = await self._call("POST", "/relay/delivery/fee",
                                {"source_address_string": pickup, "destination_address_string": dropoff})
        return {"fee_id": data["id"], "amount": int(data["total_amount"])}

    async def create(self, fee_id: int, reference: str, item_type: str, pickup_contact: dict, dropoff_contact: dict,
                     note: str = "", pin: Optional[int] = None) -> dict:
        body = {"fee_id": fee_id, "reference": reference, "item_type": item_type, "user_action": "sending",
                "source_contact": _contact(pickup_contact), "destination_contact": _contact(dropoff_contact)}
        if note:
            body["customer_delivery_note"] = note[:300]
        if pin:
            body["delivery_pin"] = pin
        data = await self._call("POST", "/relay/delivery", body)
        return {"reference": data.get("reference") or reference, "tracking_url": data.get("tracking_url", ""),
                "status": status_of(data.get("status")) or "preparing", "delivery_pin": data.get("delivery_pin"),
                "price": data.get("delivery_price")}

    async def get(self, reference: str) -> dict:
        data = await self._call("GET", f"/relay/delivery/{reference}")
        return {"reference": reference, "status": status_of(data.get("status")), "tracking_url": data.get("tracking_url", ""),
                "driver": rider_of(data), "fields": sorted(str(k) for k in data)[:60]}

    async def cancel(self, reference: str, reason: str) -> dict:
        return await self._call("POST", f"/relay/delivery/{reference}/cancel", {"reason": reason[:300] or "Cancelled"})

    async def wallet_balance(self) -> int:
        data = await self._call("GET", "/relay/wallet/balance")
        return int(data.get("balance") or data.get("available_balance") or 0)


# Chowdeck's docs use two sets of names: the delivery pages say preparing / awaiting_pickup / in_transit / success /
# rejected, the webhook events page says picked / arrived / completed (and cancel answers "cancelled"). Both mean the
# same steps, so both are read. Anything unknown is left as "" and the job keeps the status it had.
_STATUSES = {
    "preparing": "preparing", "pending": "preparing", "accepted": "preparing", "assigned": "preparing",
    "awaiting_pickup": "awaiting_pickup", "at_pickup": "awaiting_pickup",
    "in_transit": "in_transit", "picked": "in_transit", "picked_up": "in_transit", "arrived": "in_transit",
    "success": "success", "completed": "success", "complete": "success", "delivered": "success",
    "rejected": "rejected", "cancelled": "rejected", "canceled": "rejected", "failed": "rejected",
}


def status_of(raw) -> str:
    return _STATUSES.get(str(raw or "").strip().lower(), "")


# Where a delivery names its rider. Chowdeck's Relay pages don't show the rider's fields, and its test account has
# sent none so far (Dec 2026), so every likely name is read. `fields` on the booking keeps the names Chowdeck really
# sent, so the first live rider shows which ones it uses.
_RIDER_KEYS = ("driver", "rider", "dispatcher", "courier", "assigned_rider", "rider_details", "driver_details", "agent")


def _text(value, most: int = 120) -> str:
    return str(value).strip()[:most] if isinstance(value, (str, int, float)) and str(value).strip() else ""


def rider_of(data: dict) -> dict:
    """{name, phone, vehicle, plate, photo}: only what Chowdeck sent, nothing made up."""
    raw = next((data[k] for k in _RIDER_KEYS if isinstance(data.get(k), dict) and data[k]), None)
    if raw is None:
        return {}
    first, last = _text(raw.get("first_name")), _text(raw.get("last_name"))
    name = _text(raw.get("name")) or _text(raw.get("full_name")) or " ".join(x for x in (first, last) if x)
    vehicle, plate = raw.get("vehicle"), ""
    if isinstance(vehicle, dict):
        plate = _text(vehicle.get("plate_number")) or _text(vehicle.get("plate"))
        vehicle = vehicle.get("type") or vehicle.get("name") or vehicle.get("model")
    found = {"name": name,
             "phone": _text(raw.get("phone")) or _text(raw.get("phone_number")) or _text(raw.get("mobile")),
             "vehicle": _text(vehicle) or _text(raw.get("vehicle_type")),
             "plate": plate or _text(raw.get("plate_number")) or _text(raw.get("vehicle_plate")) or _text(raw.get("plate")),
             "photo": _text(raw.get("photo"), 500) or _text(raw.get("image"), 500) or _text(raw.get("avatar"), 500)
                      or _text(raw.get("profile_picture"), 500)}
    if found["photo"] and not found["photo"].startswith("https://"):
        found["photo"] = ""
    return {k: v for k, v in found.items() if v}


def default_client() -> RelayClient:
    from app.core.config import settings
    key = getattr(settings, "CHOWDECK_API_KEY", "") or ""
    if not key:
        raise DeliveryError("Delivery isn't switched on for Uri yet.", 503, "not_configured")
    return RelayClient(key, base_url_for(key, getattr(settings, "CHOWDECK_BASE_URL", "") or ""))


SANDBOX_BASE_URL = "https://console-api.chowdeck.com"


def base_url_for(key: str, configured: str = "") -> str:
    """A test key (sk_test_) belongs to Chowdeck's sandbox: test wallet, mock funding account, no real riders. Sent to
    the live address it reaches the live Relay account instead, so it always goes to the sandbox unless an address
    other than the live one was set on purpose."""
    configured = (configured or "").rstrip("/")
    if key.startswith("sk_test_") and configured in ("", DEFAULT_BASE_URL):
        return SANDBOX_BASE_URL
    return configured or DEFAULT_BASE_URL
