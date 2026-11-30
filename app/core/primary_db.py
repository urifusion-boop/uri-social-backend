"""A database handle that reads from the primary.

Production reads from replicas by default, and a replica can lag a write made a moment ago: an item that was just
created then reads as "not found", an order that was just paid reads as unpaid. Anything that writes and then reads
back in the same request (catalog, orders) uses this handle."""
from __future__ import annotations

from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReadPreference


def primary(db):
    if not isinstance(db, AsyncIOMotorDatabase) or any(k.__module__.startswith("mongomock") for k in type(db).__mro__):
        return db
    return db.client.get_database(db.name, read_preference=ReadPreference.PRIMARY)
