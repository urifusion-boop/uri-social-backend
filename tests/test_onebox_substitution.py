"""When the shop doesn't carry the exact product a customer names, Jane offers same-purpose
alternatives from the catalog (with their photos), instead of a flat "we don't have it". The match
is by meaning, so a brand the shop never stocked ("Regex cream") still finds its other creams. The
embedder is faked (a tiny bag-of-words) so the test is deterministic and spends no OpenAI credit."""
import asyncio

import pytest
from mongomock_motor import AsyncMongoMockClient

from app.agents.catalog import embeddings, indexes, items
from app.agents.inbox import choosing

B = "biz1"
VOCAB = ["cream", "moisturiser", "dry", "skin", "face", "charger", "phone", "usb", "bag"]


async def fake_embed(text: str):
    t = (text or "").lower()
    vec = [float(t.count(w)) for w in VOCAB]
    return vec if any(vec) else None


@pytest.fixture(autouse=True)
def _patch(monkeypatch):
    monkeypatch.setattr(embeddings, "embed_text", fake_embed)


def run(c):
    return asyncio.run(c)


async def _shop():
    db = AsyncMongoMockClient()["t_sub"]
    indexes.reset()
    await indexes.ensure_indexes(db)
    indexes.reset()
    await items.create_item(db, B, {"name": "Nivea Soft Cream", "description": "moisturiser for dry skin",
                                    "item_type": "physical", "category": "Creams", "availability_type": "unlimited",
                                    "price": 5000, "sku": "NSC"}, "u1")
    await items.create_item(db, B, {"name": "USB Phone Charger", "description": "fast charger for your phone",
                                    "item_type": "physical", "category": "Electronics", "availability_type": "unlimited",
                                    "price": 3000, "sku": "USB"}, "u1")
    return db


def test_a_described_need_gets_same_purpose_alternatives_with_photos():
    db = run(_shop())
    # "something for dry skin" shares no name/category word with the catalog, so the lexical match
    # finds nothing — only meaning connects it to the cream.
    assert run(choosing.ai_tools.scored(db, B, "do you have something for dry skin")) == []
    out = run(choosing.choose_first(db, B, "do you have something for dry skin"))
    assert out, "semantic fallback should offer alternatives"
    head = out[0]["text"]
    assert "CLOSE MATCHES" in head and "same purpose" in head
    assert "Nivea Soft Cream" in head
    # the cream is attached as a photo source, the charger is not
    photo_items = [s.get("item_name") for s in out[1:]]
    assert "Nivea Soft Cream" in photo_items
    assert "USB Phone Charger" not in photo_items and "USB Phone Charger" not in head


def test_no_alternatives_when_nothing_is_even_close():
    db = run(_shop())
    # a request with no shared meaning returns nothing, so Jane doesn't force an irrelevant suggestion
    assert run(choosing.choose_first(db, B, "do you sell generators")) == []


def test_a_normal_match_still_uses_the_lexical_path_unchanged():
    db = run(_shop())
    out = run(choosing.choose_first(db, B, "the Nivea cream"))
    assert out and "CHOOSING FIRST" in out[0]["text"]     # not the CLOSE MATCHES fallback
