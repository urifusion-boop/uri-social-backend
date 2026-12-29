"""What a customer pays to have an order delivered, priced by distance.

A shop that delivers through Chowdeck (delivery turned on in Delivery settings, with a pickup address) never charges a
fixed delivery fee: once the customer types their address, Chowdeck prices the route from the shop's pickup address to
theirs, and the customer pays that price plus Uri's margin. That is exactly what the shop is charged from its delivery
balance for the rider, so it breaks even on delivery. The rider is booked later from the same two addresses.

The price is kept on the order, with the address it was for, so the page can show it again without asking Chowdeck,
and an order can only ask a set number of times."""
from __future__ import annotations

import re
from datetime import timedelta
from typing import Optional

from app.agents.catalog.models import utcnow
from app.agents.orders.models import ORDERS

from . import service
from .models import DeliveryError

FIELD = "delivery_quote"
FRESH = timedelta(minutes=30)       # after this the route is priced again
MOST_QUOTES = 15                    # per order, so one page can't run up calls to Chowdeck


def relay():
    """Uri's Chowdeck client. Raises DeliveryError (not_configured) when Chowdeck isn't switched on for Uri."""
    from .chowdeck import default_client
    return default_client()


def chowdeck_on() -> bool:
    from app.core.config import settings
    return bool(getattr(settings, "CHOWDECK_API_KEY", "") or "")


async def by_distance(db, business_id: str) -> Optional[dict]:
    """The shop's delivery settings when its deliveries are priced by distance, otherwise None (the shop sets its own fee)."""
    if not chowdeck_on():
        return None
    s = await service.get_settings(db, business_id)
    return s if s.get("enabled") and (s.get("pickup_address") or "").strip() else None


def area(address: str) -> str:
    """The part of the shop's pickup address a customer sees: its last two parts ("Lekki Phase 1, Lagos"), never the
    house number."""
    parts = [p.strip() for p in (address or "").split(",") if p.strip()]
    return ", ".join(parts[-2:]) if len(parts) > 2 else ", ".join(parts[-1:])


def _key(address: str) -> str:
    return re.sub(r"\s+", " ", address or "").strip().lower()


def _naive(at):
    return at.replace(tzinfo=None) if getattr(at, "tzinfo", None) else at


def kept(order: dict, address: str, pickup_address: str) -> Optional[dict]:
    """The price already on the order, while it is for this address and this pickup point and still fresh."""
    q = order.get(FIELD) or {}
    if not q or q.get("key") != _key(address) or q.get("pickup_address") != pickup_address:
        return None
    return q if q.get("at") and _naive(q["at"]) > utcnow() - FRESH else None


def shown(q: Optional[dict]) -> Optional[dict]:
    """What the customer sees: the price, and from where to where. Chowdeck's own price never leaves the server."""
    return {"price": q["price"], "from": q["from"], "to": q["address"]} if q else None


async def price(db, order: dict, address: str, settings: Optional[dict] = None) -> dict:
    """The delivery price for this order to this address, from the order when it has a fresh one, otherwise from Chowdeck.
    Raises DeliveryError with a message for the customer."""
    from .chowdeck import ChowdeckError
    s = settings or await by_distance(db, order["business_id"])
    if not s:
        raise DeliveryError("This shop sets its own delivery fee.", 409, "not_by_distance")
    address = re.sub(r"\s+", " ", address or "").strip()[:300]
    if len(address) < 6:
        raise DeliveryError("Enter the full address", 400, "no_address")
    if q := kept(order, address, s["pickup_address"]):
        return q
    if (order.get("delivery_quotes") or 0) >= MOST_QUOTES:
        raise DeliveryError("Too many tries. Ask in the chat and the shop will help.", 429, "too_many")
    await db[ORDERS].update_one({"_id": order["_id"]}, {"$inc": {"delivery_quotes": 1}})
    try:
        got = await relay().quote(s["pickup_address"], address)
    except DeliveryError:
        raise DeliveryError("Delivery prices aren't available right now. Try again in a minute.", 503, "not_configured")
    except ChowdeckError as e:
        print(f"[Delivery] {order.get('order_number')} not priced: {e.status} {str(e)[:200]}", flush=True)
        if e.status == 0 or e.status >= 500:
            raise DeliveryError("We couldn't get the delivery price just now. Try again in a minute.", 503, "quote_failed") from e
        raise DeliveryError("We couldn't find that address. Add the street, area and city.", 422, "unpriced") from e
    q = {"key": _key(address), "address": address, "pickup_address": s["pickup_address"], "from": area(s["pickup_address"]),
         "price": service.customer_price(got["amount"], await service.margin_pct(db)), "chowdeck_amount": got["amount"],
         "fee_id": got["fee_id"], "at": utcnow()}
    await db[ORDERS].update_one({"_id": order["_id"]}, {"$set": {FIELD: q}})
    return q
