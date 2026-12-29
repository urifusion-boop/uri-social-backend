"""Same-purpose matching: Jane should find the shop's creams when a customer asks for "a cream for
dry skin", even a brand the shop doesn't carry, and never offer a phone charger instead. The embedder
is faked with a tiny bag-of-words so the test is deterministic and spends no OpenAI credit; only the
ranking, caching and category logic are under test."""
import asyncio

import pytest
from mongomock_motor import AsyncMongoMockClient

from app.agents.catalog import embeddings
from app.agents.catalog.models import ITEMS

W = "w1"
VOCAB = ["cream", "moisturiser", "dry", "skin", "face", "bag", "leather", "tote", "phone", "charger", "usb"]
CALLS = {"n": 0}


async def fake_embed(text: str):
    CALLS["n"] += 1
    t = (text or "").lower()
    vec = [float(t.count(w)) for w in VOCAB]
    return vec if any(vec) else None


@pytest.fixture(autouse=True)
def _patch(monkeypatch):
    CALLS["n"] = 0
    monkeypatch.setattr(embeddings, "embed_text", fake_embed)


def run(c):
    return asyncio.get_event_loop().run_until_complete(c)


def _db_with_items():
    db = AsyncMongoMockClient()["t_embed"]
    items = [
        {"_id": "creamA", "business_id": W, "status": "active", "name": "Rexona Face Cream",
         "category": "Creams", "description": "moisturiser for dry skin", "sales_notes": ""},
        {"_id": "creamB", "business_id": W, "status": "active", "name": "Nivea Soft Cream",
         "category": "Creams", "description": "cream for face and skin", "sales_notes": ""},
        {"_id": "charger", "business_id": W, "status": "active", "name": "USB Phone Charger",
         "category": "Electronics", "description": "fast charger for your phone", "sales_notes": ""},
    ]
    run(db[ITEMS].insert_many(items))
    return db


def test_item_text_folds_in_options_and_attributes():
    item = {"name": "Nivea", "category": "Creams", "description": "soft", "sales_notes": "best seller"}
    variants = [{"name": "200ml", "attributes": {"scent": "aloe"}}]
    text = embeddings.item_text(item, variants)
    assert "Nivea" in text and "Creams" in text and "soft" in text and "best seller" in text
    assert "200ml" in text and "scent: aloe" in text


def test_item_text_folds_in_item_level_tags_and_attributes():
    item = {"name": "Nivea", "category": "Creams", "description": "", "sales_notes": "",
            "tags": ["for dry skin", "unisex"], "attributes": {"skin type": "dry", "size": "200ml"}}
    text = embeddings.item_text(item)
    assert "for dry skin" in text and "unisex" in text
    assert "skin type: dry" in text and "size: 200ml" in text


def test_a_cream_query_finds_creams_not_the_charger():
    db = _db_with_items()
    ranked = run(embeddings.rank_by_query(db, W, "a cream for dry skin"))
    ids = [i["_id"] for _, i in ranked]
    assert "creamA" in ids and "creamB" in ids
    assert "charger" not in ids                      # unrelated, below the threshold


def test_same_purpose_suggests_the_other_cream_not_the_charger():
    db = _db_with_items()
    creamA = run(db[ITEMS].find_one({"_id": "creamA"}))
    alts = run(embeddings.same_purpose(db, W, creamA))
    ids = [i["_id"] for _, i in alts]
    assert ids and ids[0] == "creamB"
    assert "charger" not in ids
    assert "creamA" not in ids                       # never suggests the item itself


def test_embeddings_are_cached_by_fingerprint_and_not_recomputed():
    db = _db_with_items()
    run(embeddings.rank_by_query(db, W, "cream"))
    first = CALLS["n"]
    assert first >= 4                                # 1 query + 3 items on the cold run
    run(embeddings.rank_by_query(db, W, "cream"))     # same query + items unchanged
    assert CALLS["n"] == first + 1                    # only the query is embedded again, items are cached
    stored = run(db[ITEMS].find_one({"_id": "creamA"}))
    assert stored.get("embedding") and stored.get("embed_fp")


def test_editing_a_product_reembeds_only_that_product():
    db = _db_with_items()
    run(embeddings.rank_by_query(db, W, "cream"))
    base = CALLS["n"]
    run(db[ITEMS].update_one({"_id": "creamA"}, {"$set": {"description": "leather tote bag now"}}))
    run(embeddings.rank_by_query(db, W, "cream"))
    assert CALLS["n"] == base + 2                      # 1 query + only creamA re-embedded


def test_an_unembeddable_query_returns_nothing_so_the_caller_keeps_lexical():
    db = _db_with_items()
    assert run(embeddings.rank_by_query(db, W, "   ")) == []
    assert run(embeddings.rank_by_query(db, W, "xyzzy qwerty")) == []   # no shared vocab -> fake returns None
