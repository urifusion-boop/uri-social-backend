"""Lookup indexes. Uniqueness here doesn't rest on indexes: ledger rows and booking locks use _id."""
from __future__ import annotations

from .models import JOBS, LEDGER, TOPUPS


async def ensure_indexes(db) -> None:
    spec = [
        (JOBS, [("status", 1)], {"name": "delivery_job_status"}),
        (JOBS, [("business_id", 1), ("order_id", 1), ("created_at", -1)], {"name": "delivery_job_order"}),
        (LEDGER, [("business_id", 1), ("created_at", -1)], {"name": "delivery_ledger_recent"}),
        (TOPUPS, [("business_id", 1), ("created_at", -1)], {"name": "delivery_topup_recent"}),
    ]
    for collection, keys, options in spec:
        try:
            await db[collection].create_index(keys, **options)
        except Exception as e:
            print(f"[Delivery] index {options['name']} not created: {e}", flush=True)
