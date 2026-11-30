"""Deleting an item for good, and reading from the primary so a new item is never 'not found'."""
import asyncio

from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ReadPreference

from app.core.primary_db import primary
from tests.test_catalog_api import env, shoe  # noqa: F401


def test_an_item_nobody_used_can_be_deleted_for_good_and_one_with_history_cannot(env):
    mistake = shoe(env, sku="M1", name="Mistake")
    assert env.delete(f"/catalog/items/{mistake['id']}", params={"permanent": "true"}).json() == {"deleted": True}
    assert env.get(f"/catalog/items/{mistake['id']}").status_code == 404
    assert asyncio.run(env.db["catalog_stock"].count_documents({"item_id": mistake["id"]})) == 0
    sold = shoe(env, sku="S1", name="Sold")
    env.post("/catalog/reservations", json={"item_id": sold["id"], "quantity": 1, "idempotency_key": "k"})
    res = env.delete(f"/catalog/items/{sold['id']}", params={"permanent": "true"})
    assert res.status_code == 409 and "archived" in res.json()["detail"]
    assert env.delete(f"/catalog/items/{sold['id']}").json()["status"] == "archived"


def test_the_catalog_reads_from_the_primary_so_a_new_item_is_found_straight_away(env):
    real = AsyncIOMotorClient("mongodb://localhost:27017/?readPreference=secondaryPreferred", connect=False)["x"]
    assert real.read_preference.mode != ReadPreference.PRIMARY.mode
    assert primary(real).read_preference.mode == ReadPreference.PRIMARY.mode
    assert env.get(f"/catalog/items/{shoe(env, sku='N1')['id']}").status_code == 200
