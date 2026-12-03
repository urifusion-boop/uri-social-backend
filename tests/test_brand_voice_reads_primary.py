"""
Generating a Brand Voice wrote the profile and read it straight back. Prod reads from
replicas by default, a replica can be a moment behind, the read found nothing and the
request crashed ("Couldn't build the profile right now", live 2026-11-30). Every Brand
Voice endpoint now reads from the primary.
"""
import asyncio

from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ReadPreference

from app.agents.inbox import voice_router


def test_brand_voice_reads_go_to_the_primary():
    client = AsyncIOMotorClient("mongodb://localhost:27017", readPreference="secondaryPreferred",
                                serverSelectionTimeoutMS=1, connect=False)
    db = client["urisocial"]
    assert db.read_preference != ReadPreference.PRIMARY
    primary = asyncio.get_event_loop().run_until_complete(voice_router._primary_db(db))
    assert primary.read_preference == ReadPreference.PRIMARY and primary.name == "urisocial"


def test_every_brand_voice_endpoint_uses_it():
    from fastapi.params import Depends as DependsParam
    import inspect
    for route in voice_router.router.routes:
        for p in inspect.signature(route.endpoint).parameters.values():
            if isinstance(p.default, DependsParam) and p.name == "db":
                assert p.default.dependency is voice_router._primary_db, route.path
