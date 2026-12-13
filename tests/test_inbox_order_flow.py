"""Jane starts an order from buying intent; only the customer's own yes, after seeing the summary, confirms it."""
import asyncio
from datetime import timedelta

from bson import ObjectId
from mongomock_motor import AsyncMongoMockClient

from app.agents.catalog import indexes as catalog_indexes, items
from app.agents.inbox import order_flow
from app.agents.inbox.entities import now
from app.agents.orders import indexes as order_indexes
from app.agents.orders.models import ORDERS

W = "w1"


def run(c):
    return asyncio.run(c)


async def setup():
    db = AsyncMongoMockClient()["t"]
    catalog_indexes.reset()
    order_indexes.reset()
    shoe = await items.create_item(db, W, {"name": "Air Max", "description": "Shoe", "item_type": "physical", "category": "shoes",
                                           "price": 45000, "initial_quantity": 2, "sku": "AM"}, "u")
    conv = {"_id": ObjectId(), "display_name": "Ada", "platform": "instagram", "kind": "dm"}
    return db, shoe, conv, str(conv["_id"])


def llm_says(intent, items_=None):
    async def llm(system, user):
        return {"intent": intent, "items": items_ or []}
    return llm


def msg(direction, text, at=None):
    return {"id": text, "direction": direction, "text": text, "received_at": at or now()}


def test_buying_intent_makes_a_summary_and_reserves_nothing():
    async def go():
        db, shoe, conv, cid = await setup()
        out = await order_flow.step(db, W, conv, cid, "I'll take the air max", [msg("inbound", "I'll take the air max")], "m1",
                                    llm_says("order", [{"name": "Air Max", "quantity": 1}]))
        assert "ORDER SUMMARY ORD-00001" in out[0]["text"] and "₦45,000" in out[0]["text"] and "not confirmed" in out[0]["text"]
        order = await db[ORDERS].find_one({})
        assert order["status"] == "awaiting_customer" and order["source_ref"] == cid
        assert (await db["catalog_stock"].find_one({"item_id": shoe["_id"]}))["reserved"] == 0
        again = await order_flow.step(db, W, conv, cid, "I'll take the air max", [msg("inbound", "I'll take the air max")], "m1",
                                      llm_says("order", [{"name": "Air Max", "quantity": 1}]))
        assert await db[ORDERS].count_documents({}) == 1 and again
    run(go())


def test_a_yes_only_confirms_after_the_customer_was_sent_the_summary():
    async def go():
        db, shoe, conv, cid = await setup()
        await order_flow.step(db, W, conv, cid, "air max please", [msg("inbound", "air max please")], "m1",
                              llm_says("order", [{"name": "Air Max", "quantity": 1}]))
        yes = [msg("inbound", "air max please"), msg("inbound", "yes")]
        out = await order_flow.step(db, W, conv, cid, "yes", yes, "m2", llm_says("accept"))
        assert "OPEN ORDER" in out[0]["text"], "no reply with the summary went out yet, so a yes confirms nothing"
        assert (await db[ORDERS].find_one({}))["status"] == "awaiting_customer"
        sent = [msg("inbound", "air max please"), msg("outbound", "Summary...", now() + timedelta(seconds=5)), msg("inbound", "yes")]
        out = await order_flow.step(db, W, conv, cid, "yes", sent, "m3", llm_says("accept"))
        assert "CONFIRMED" in out[0]["text"] and "NOT been received" in out[0]["text"]
        assert (await db[ORDERS].find_one({}))["status"] == "confirmed"
        assert (await db["catalog_stock"].find_one({"item_id": shoe["_id"]}))["reserved"] == 1
    run(go())


def test_a_failed_confirmation_is_reported_not_promised():
    async def go():
        db, shoe, conv, cid = await setup()
        await order_flow.step(db, W, conv, cid, "2 air max", [msg("inbound", "2 air max")], "m1",
                              llm_says("order", [{"name": "Air Max", "quantity": 2}]))
        await items.update_item(db, W, shoe["_id"], {"price": 50000}, "u")
        sent = [msg("outbound", "Summary", now() + timedelta(seconds=5)), msg("inbound", "yes")]
        out = await order_flow.step(db, W, conv, cid, "yes", sent, "m2", llm_says("accept"))
        assert "COULD NOT BE CONFIRMED" in out[0]["text"] and "price changed" in out[0]["text"]
        assert (await db[ORDERS].find_one({}))["status"] == "awaiting_customer"
    run(go())


def test_declining_cancels_and_questions_touch_nothing():
    async def go():
        db, shoe, conv, cid = await setup()
        assert await order_flow.step(db, W, conv, cid, "what time do you close", [], "m0", llm_says("none")) == []
        await order_flow.step(db, W, conv, cid, "air max", [msg("inbound", "air max")], "m1",
                              llm_says("order", [{"name": "Air Max", "quantity": 1}]))
        out = await order_flow.step(db, W, conv, cid, "never mind", [msg("inbound", "never mind")], "m2", llm_says("decline"))
        assert "CANCELLED" in out[0]["text"] and (await db[ORDERS].find_one({}))["status"] == "cancelled"
    run(go())


def test_an_unmatched_item_starts_no_order():
    async def go():
        db, shoe, conv, cid = await setup()
        out = await order_flow.step(db, W, conv, cid, "air max", [msg("inbound", "air max")], "m1",
                                    llm_says("order", [{"name": "Rocket Boots", "quantity": 1}]))
        assert "ORDER NOT STARTED" in out[0]["text"] and await db[ORDERS].count_documents({}) == 0
    run(go())


def test_asking_for_something_else_replaces_the_open_order_instead_of_confirming_it():
    async def go():
        db, shoe, conv, cid = await setup()
        hoodie = await items.create_item(db, W, {"name": "Hoodie", "description": "Black hoodie", "item_type": "physical", "category": "wear",
                                                 "price": 18000, "initial_quantity": 3, "sku": "HD"}, "u")
        await order_flow.step(db, W, conv, cid, "air max", [msg("inbound", "air max")], "m1",
                              llm_says("order", [{"name": "Air Max", "quantity": 1}]))
        sent = [msg("inbound", "air max"), msg("outbound", "Summary", now() + timedelta(seconds=5)), msg("inbound", "the hoodie, yes")]
        out = await order_flow.step(db, W, conv, cid, "the hoodie, yes", sent, "m2", llm_says("order", [{"name": "Hoodie", "quantity": 1}]))
        assert "ORDER SUMMARY ORD-00002" in out[0]["text"] and "Hoodie" in out[0]["text"] and "replaces ORD-00001" in out[0]["text"]
        statuses = {o["order_number"]: o["status"] for o in await db[ORDERS].find({}).to_list(None)}
        assert statuses == {"ORD-00001": "cancelled", "ORD-00002": "awaiting_customer"}
        for stock in await db["catalog_stock"].find({}).to_list(None):
            assert stock["reserved"] == 0
        out = await order_flow.step(db, W, conv, cid, "rocket", sent, "m3", llm_says("order", [{"name": "Rocket Boots", "quantity": 1}]))
        assert "ORD-00002" in out[0]["text"] and "unchanged" in out[0]["text"]
        assert (await db[ORDERS].find_one({"order_number": "ORD-00002"}))["status"] == "awaiting_customer"
        assert hoodie
    run(go())


def test_a_size_in_words_picks_the_variant_and_a_yes_with_no_order_confirms_nothing():
    async def go():
        db, shoe, conv, cid = await setup()
        hoodie = await items.create_item(db, W, {"name": "Hoodie", "description": "Black hoodie", "item_type": "physical", "category": "wear",
                                                 "price": 18000, "initial_quantity": None, "sku": "HD"}, "u")
        for name, qty in (("Black / M", 3), ("Black / L", 2)):
            await items.create_variant(db, W, hoodie["_id"], {"name": name, "initial_quantity": qty}, "u")
        out = await order_flow.step(db, W, conv, cid, "large", [msg("inbound", "i want the hoodie"), msg("inbound", "large")], "m1",
                                    llm_says("order", [{"name": "Hoodie", "quantity": 1, "option": "large"}]))
        assert "Black / L" in out[0]["text"] and "ORDER SUMMARY" in out[0]["text"]
        await db[ORDERS].delete_many({})
        out = await order_flow.step(db, W, conv, cid, "yes", [msg("inbound", "hoodie"), msg("inbound", "yes")], "m2", llm_says("accept"))
        assert "NO ORDER EXISTS" in out[0]["text"] and await db[ORDERS].count_documents({}) == 0
    run(go())


async def _confirmed_by_chat(db, cid, conv, qty=1):
    await order_flow.step(db, W, conv, cid, "air max", [msg("inbound", "air max")], "m1",
                          llm_says("order", [{"name": "Air Max", "quantity": qty}]))
    sent = [msg("outbound", "Summary", now() + timedelta(seconds=5)), msg("inbound", "yes")]
    await order_flow.step(db, W, conv, cid, "yes", sent, "m2", llm_says("accept"))


def test_a_customer_can_cancel_a_confirmed_unpaid_order_and_the_stock_comes_back():
    async def go():
        db, shoe, conv, cid = await setup()
        await _confirmed_by_chat(db, cid, conv, 2)
        stock = lambda: db["catalog_stock"].find_one({"item_id": shoe["_id"]})
        assert (await stock())["reserved"] == 2
        out = await order_flow.step(db, W, conv, cid, "cancel it", [msg("inbound", "cancel it")], "m3", llm_says("decline"))
        assert "CANCELLED" in out[0]["text"]
        assert (await db[ORDERS].find_one({}))["status"] == "cancelled" and (await stock())["reserved"] == 0
        out = await order_flow.step(db, W, conv, cid, "actually yes", [msg("inbound", "air max"), msg("inbound", "actually yes")], "m4",
                                    llm_says("accept"))
        assert "NO ORDER EXISTS" in out[0]["text"], "a yes after cancelling confirms nothing"
        again = await order_flow.step(db, W, conv, cid, "air max again", [msg("inbound", "air max again")], "m5",
                                      llm_says("order", [{"name": "Air Max", "quantity": 1}]))
        assert "ORDER SUMMARY ORD-00002" in again[0]["text"], "a fresh order starts cleanly after a cancellation"
    run(go())


def test_a_customer_cannot_cancel_an_order_that_already_has_a_payment():
    async def go():
        db, shoe, conv, cid = await setup()
        await _confirmed_by_chat(db, cid, conv)
        from app.agents.orders import service
        order = await db[ORDERS].find_one({})
        await service.record_payment(db, W, order["_id"], 1000, "merchant_recorded", "u")
        out = await order_flow.step(db, W, conv, cid, "cancel", [msg("inbound", "cancel")], "m3", llm_says("decline"))
        assert "NOT cancelled" in out[0]["text"] and "team will review" in out[0]["text"]
        assert (await db[ORDERS].find_one({}))["status"] == "confirmed"
    run(go())


def test_two_customers_get_their_own_orders_and_one_cannot_confirm_the_others():
    async def go():
        db, shoe, conv, cid = await setup()
        from bson import ObjectId
        other = {"_id": ObjectId(), "display_name": "Bola", "platform": "instagram", "kind": "dm"}
        oid = str(other["_id"])
        await order_flow.step(db, W, conv, cid, "air max", [msg("inbound", "air max")], "a1", llm_says("order", [{"name": "Air Max", "quantity": 1}]))
        out = await order_flow.step(db, W, other, oid, "yes", [msg("outbound", "x", now() + timedelta(seconds=5)), msg("inbound", "yes")], "b1",
                                    llm_says("accept"))
        assert out == [] or "NO ORDER EXISTS" in out[0]["text"]
        assert (await db[ORDERS].find_one({}))["status"] == "awaiting_customer", "Bola's yes did not confirm Ada's order"
    run(go())


def test_asking_for_more_than_is_in_stock_is_reported_not_confirmed():
    async def go():
        db, shoe, conv, cid = await setup()
        await order_flow.step(db, W, conv, cid, "5 air max", [msg("inbound", "5 air max")], "m1",
                              llm_says("order", [{"name": "Air Max", "quantity": 5}]))
        sent = [msg("outbound", "Summary", now() + timedelta(seconds=5)), msg("inbound", "yes")]
        out = await order_flow.step(db, W, conv, cid, "yes", sent, "m2", llm_says("accept"))
        assert "COULD NOT BE CONFIRMED" in out[0]["text"]
        assert (await db["catalog_stock"].find_one({"item_id": shoe["_id"]}))["reserved"] == 0
    run(go())


# ── Items bought through a link (subscriptions, online checkout, booking pages) ──

async def _plan(db):
    return await items.create_item(db, W, {"name": "Pro Plan", "description": "Monthly plan", "item_type": "digital",
                                           "category": "plans", "price": 75000, "billing_interval": "monthly",
                                           "order_via": "link", "order_link": "https://example.com/signup"}, "u")


def test_an_item_bought_through_a_link_gets_the_link_and_no_order():
    async def go():
        db, shoe, conv, cid = await setup()
        await _plan(db)
        out = await order_flow.step(db, W, conv, cid, "I want to buy the pro plan", [msg("inbound", "I want to buy the pro plan")],
                                    "m1", llm_says("order", [{"name": "Pro Plan", "quantity": 1}]))
        assert len(out) == 1 and "https://example.com/signup" in out[0]["text"] and "NOT IN THIS CHAT" in out[0]["text"]
        assert "reply yes" in out[0]["text"] and "do not" in out[0]["text"].lower()
        assert await db[ORDERS].count_documents({}) == 0, "no order, so nothing to confirm, chase or cancel later"
        # A "yes" afterwards has no order to confirm.
        then = [msg("inbound", "I want to buy the pro plan"), msg("outbound", "Sign up here: https://example.com/signup"),
                msg("inbound", "yes")]
        out = await order_flow.step(db, W, conv, cid, "yes", then, "m2", llm_says("accept"))
        assert "NO ORDER EXISTS" in out[0]["text"] and await db[ORDERS].count_documents({}) == 0
    run(go())


def test_a_mixed_request_orders_the_chat_items_and_links_the_rest():
    async def go():
        db, shoe, conv, cid = await setup()
        await _plan(db)
        out = await order_flow.step(db, W, conv, cid, "air max and the pro plan", [msg("inbound", "air max and the pro plan")],
                                    "m1", llm_says("order", [{"name": "Air Max", "quantity": 1}, {"name": "Pro Plan", "quantity": 1}]))
        texts = " | ".join(s["text"] for s in out)
        assert "ORDER SUMMARY" in texts and "Air Max" in texts and "https://example.com/signup" in texts
        order = await db[ORDERS].find_one({})
        assert [l["snapshot"]["name"] for l in order["lines"]] == ["Air Max"]
    run(go())


def test_the_buying_link_is_checked_when_saved():
    import pytest
    from app.agents.catalog.models import CatalogError, normalize_item
    base = {"name": "Pro", "description": "d", "item_type": "digital", "category": "c", "price": 1}
    assert normalize_item(base)["order_via"] == "chat" and normalize_item(base)["order_link"] == ""
    with pytest.raises(CatalogError):
        normalize_item({**base, "order_via": "link"})
    with pytest.raises(CatalogError):
        normalize_item({**base, "order_via": "link", "order_link": "urisocial.com/signup"})
    with pytest.raises(CatalogError):
        normalize_item({**base, "order_via": "website"})
    ok = normalize_item({**base, "order_via": "link", "order_link": "https://urisocial.com/signup"})
    assert ok["order_via"] == "link" and ok["order_link"] == "https://urisocial.com/signup"
    assert normalize_item({"price": 2}, existing=ok)["order_link"] == "https://urisocial.com/signup", "an edit keeps the link"
