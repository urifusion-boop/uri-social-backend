"""The admin money view for delivery and the Uri commission.

Since the split sends Uri's 2% commission and the delivery fee straight to Uri's own account, and Uri
pays every rider from its Chowdeck wallet, the numbers an admin needs are: how much is in that wallet,
how much delivery money came in versus what the riders cost (the delivery margin), and how much
commission came in. This reads them from the payment records and the rider jobs; nothing is a running
debt a shop owes, so there's no balance to settle, only income and cost to watch."""
from __future__ import annotations

from typing import Optional

from app.agents.orders.models import PAYMENTS

from .models import FAILED, JOBS


async def _sum(db, collection: str, match: dict, field: str) -> int:
    rows = await db[collection].aggregate([
        {"$match": match},
        {"$group": {"_id": None, "total": {"$sum": f"${field}"}, "n": {"$sum": 1}}}]).to_list(1)
    return (rows[0]["total"] if rows else 0) or 0, (rows[0]["n"] if rows else 0)


async def admin_overview(db, relay=None) -> dict:
    """Uri's delivery and commission money across every business, in kobo. `relay` (optional) reads the
    live Chowdeck wallet balance; left out, the wallet reads as unknown rather than failing the page."""
    paid = {"status": "paid", "source": "provider"}
    commission, _ = await _sum(db, PAYMENTS, paid, "online.fee_taken")
    delivery_in, deliveries = await _sum(db, PAYMENTS, {**paid, "online.delivery_taken": {"$gt": 0}}, "online.delivery_taken")
    # What the riders actually cost Uri: bookings that reached Chowdeck (have a reference), not failed ones.
    rider_cost, riders = await _sum(db, JOBS, {"chowdeck_reference": {"$exists": True}, "status": {"$ne": FAILED}}, "chowdeck_amount")

    wallet: Optional[int] = None
    if relay is not None:
        try:
            wallet = await relay.wallet_balance()
        except Exception as e:                       # the wallet must never break the page
            print(f"[Delivery] admin overview couldn't read the Chowdeck wallet: {e}", flush=True)

    return {
        "currency": "NGN",
        "chowdeck_wallet": wallet,                   # kobo in Uri's Chowdeck wallet (None if unreadable)
        "commission": commission,                    # Uri's 2% from sales, collected at the split
        "delivery": {
            "collected": delivery_in,                # delivery fees customers paid, routed to Uri
            "rider_cost": rider_cost,                # what Uri paid Chowdeck for those riders
            "margin": delivery_in - rider_cost,      # Uri's delivery margin (the 10% and any spread)
            "deliveries": deliveries,
            "riders_booked": riders,
        },
    }
