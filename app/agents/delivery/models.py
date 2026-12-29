"""Collections, statuses and the one error type. Money is integer kobo throughout."""
from __future__ import annotations

from typing import Any

SETTINGS = "delivery_settings"
BALANCES = "delivery_balances"
LEDGER = "delivery_ledger"
JOBS = "delivery_jobs"
LOCKS = "delivery_locks"          # _id = order_id while that order has a rider booked or being booked
TOPUPS = "delivery_topups"
CONFIG = "delivery_config"        # _id = "global": platform-wide delivery knobs (Uri's margin), set by an admin

# Chowdeck Relay statuses, plus our own: booking (between charge and Chowdeck's answer), failed, cancelled.
BOOKING, PREPARING, AWAITING_PICKUP, IN_TRANSIT, SUCCESS, REJECTED = (
    "booking", "preparing", "awaiting_pickup", "in_transit", "success", "rejected")
FAILED, CANCELLED = "failed", "cancelled"
ACTIVE = (BOOKING, PREPARING, AWAITING_PICKUP, IN_TRANSIT)
CANCELLABLE = (PREPARING, AWAITING_PICKUP)
TERMINAL = (SUCCESS, REJECTED, FAILED, CANCELLED)


class DeliveryError(Exception):
    def __init__(self, detail: str, status: int = 400, reason: str = "", **extra: Any):
        super().__init__(detail)
        self.detail, self.status, self.reason, self.extra = detail, status, reason, extra
