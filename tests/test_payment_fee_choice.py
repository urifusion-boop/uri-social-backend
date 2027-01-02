"""Who pays the payment fees: the customer on top of the price (the default), or the shop out of its price."""
import asyncio

import pytest
from bson import ObjectId
from mongomock_motor import AsyncMongoMockClient

from app.agents.catalog import indexes as catalog_indexes, items
from app.agents.checkout import switches
from app.agents.checkout.payments import accounts
from app.agents.checkout.payments.fee import payment_fee, rule, uri_fee
from app.agents.checkout.payments.squad import Squad
from app.agents.orders import indexes as order_indexes, service

pytestmark = pytest.mark.payment_fee
W = "w1"
SHAPE = Squad.FEE                                 # the active provider's fee shape, as _fee_rule would pass it
SQUAD_MOST = SHAPE["most"]


def run(c):
    return asyncio.run(c)


def use_squad(monkeypatch):
    """A configured provider, so an order's fee rule carries Squad's rate the way it does in production."""
    async def provider():
        return Squad("sandbox_sk_x")
    monkeypatch.setattr(accounts, "provider", provider)


def srule(on, uri):
    return rule(on, uri, SHAPE)


def company_on_items(items):
    """The payment company's headline rate on the items only, capped at its own most — what the customer's fee now
    carries for the company (no flat, no delivery)."""
    return min(items * 120 // 10_000, SQUAD_MOST)


@pytest.mark.parametrize("naira", [500, 5_000, 15_000, 99_999, 125_000, 2_000_000])
def test_the_fee_is_a_clean_cut_of_the_items_only(naira):
    items = naira * 100
    fee = payment_fee(items, items, srule(True, True))
    assert fee % 100 == 0, "whole naira"
    want = -(-(min(items * 2 // 100, 200_000) + company_on_items(items)) // 100) * 100
    assert fee == want, "Uri's cut on the items + the company's rate on the items, rounded up"
    assert payment_fee(items, items + 9_999_999, srule(True, True)) == fee, "delivery never changes the fee"


def test_5000_becomes_5160_and_no_rule_means_no_fee():
    # N5,000 of items: Uri 2% = N100, Squad 1.2% = N60 -> N160
    assert payment_fee(500_000, 500_000, srule(True, True)) == 16_000
    assert payment_fee(500_000, 500_000, srule(True, False)) == 6_000, "where Uri's fee isn't charged, only the company's is added"
    assert payment_fee(500_000, 500_000, srule(False, True)) == 0 and payment_fee(500_000, 500_000, None) == 0
    big = payment_fee(20_000_000, 20_000_000, srule(True, True))
    assert big == 200_000 + 150_000, "both caps"


def test_the_fee_reads_as_the_tiered_total_rate_on_the_goods():
    """Two-tier config (Uri 1% up to N20k, 0.5% above) + a 1.5% company rate: the customer sees a flat 2.5% / 2% of the
    goods, with the delivery charge making no difference."""
    paystack = {"bp": 150, "most": 200_000, "flat": 10_000, "flat_from": 250_000}
    tiers = [{"up_to": 20_000_00, "bp": 100, "cap": 200_000, "min": 0, "flat": 0},
             {"up_to": None, "bp": 50, "cap": 200_000, "min": 0, "flat": 0}]
    r = rule(on=True, uri=True, provider_fee=paystack, cfg={"enabled": True, "tiers": tiers})
    assert payment_fee(27_000_00, 27_000_00 + 2_475_00, r) == 540_00, "items N27,000 (>N20k) -> 2% = N540, delivery ignored"
    assert payment_fee(10_000_00, 10_000_00, r) == 250_00, "items N10,000 (<=N20k) -> 2.5% = N250"


async def _shop(on=None):
    db = AsyncMongoMockClient()["t"]
    catalog_indexes.reset()
    order_indexes.reset()
    bag = await items.create_item(db, W, {"name": "Tote", "description": "Bag", "item_type": "physical", "category": "bags",
                                          "price": 5000, "initial_quantity": 5}, "u")
    if on is not None:
        await switches.save(db, W, {"fees_on_customer": on}, "owner")
    return db, bag


async def _order(db, bag):
    return await service.create_order(db, W, {"source": "onebox", "source_ref": str(ObjectId()),
                                              "items": [{"catalog_item_id": bag["_id"], "quantity": 1}]}, "jane")


def test_new_shops_add_the_fee_and_a_shop_can_take_it_from_its_price(monkeypatch):
    monkeypatch.setattr("app.agents.checkout.fees.since", lambda: __import__("datetime").datetime(2026, 12, 1))
    use_squad(monkeypatch)

    async def go():
        db, bag = await _shop()
        assert (await switches.read(db, W))["fees_on_customer"] is True
        order = await _order(db, bag)
        assert (order["subtotal"], order["payment_fee"], order["total"]) == (500_000, 16_000, 516_000)
        assert uri_fee(order, 0) == 0 and uri_fee({**order, "paid_amount": order["total"]}, order["total"]) == 10_000, \
            "Uri's 2% is still on the items, not on the fee"

        await switches.save(db, W, {"fees_on_customer": False}, "owner")
        mine = await _order(db, bag)
        assert (mine["payment_fee"], mine["total"]) == (0, 500_000)
        again = await service.get_order(db, W, order["_id"])
        assert again["total"] == 516_000, "an order keeps the rule it was made under"
        with pytest.raises(Exception):
            await switches.save(db, W, {"fees_on_customer": "yes"}, "owner")
    run(go())


def test_the_fee_follows_the_order_when_it_changes(monkeypatch):
    monkeypatch.setattr("app.agents.checkout.fees.since", lambda: None)
    use_squad(monkeypatch)

    async def go():
        db, bag = await _shop()
        order = await _order(db, bag)
        assert order["payment_fee"] == 6_000, "staging without Uri's fee: the company's only"
        two = await service.update_draft(db, W, order["_id"], {"items": [{"catalog_item_id": bag["_id"], "quantity": 2}]}, "u")
        assert two["subtotal"] == 1_000_000 and two["payment_fee"] == payment_fee(1_000_000, 1_000_000, two["fee_rule"])
        assert two["total"] == two["subtotal"] + two["payment_fee"] and two["due_amount"] == two["total"]
    run(go())
