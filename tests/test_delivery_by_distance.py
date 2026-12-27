"""Delivery priced by distance: a shop that delivers through Chowdeck never charges a fixed fee. The customer pays
Chowdeck's price from the shop's pickup point to their own address, plus Uri's margin, shown as from where to where."""
import pytest

from app.agents.checkout.router import router as checkout_router  # noqa: F401
from app.agents.delivery import pricing, service as delivery
from app.agents.delivery.chowdeck import ChowdeckError
from app.agents.inbox import business
from app.agents.orders.models import ORDERS
from tests.test_checkout import ADA, details, env as checkout_env, place, start  # noqa: F401
from tests.test_orders import env as orders_env  # noqa: F401
from tests.test_orders_scenarios import run

PICKUP = "4 Admiralty Road, Lekki Phase 1, Lagos"


class Relay:
    """Chowdeck: a price per drop-off address (kobo), or an error."""

    def __init__(self, prices=None, error=None):
        self.prices, self.error, self.calls = prices or {}, error, []

    async def quote(self, pickup, dropoff):
        self.calls.append((pickup, dropoff))
        if self.error:
            raise self.error
        return {"fee_id": len(self.calls), "amount": self.prices.get(dropoff, 150_000)}


@pytest.fixture()
def env(checkout_env, monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "CHOWDECK_API_KEY", "sk_test_x", raising=False)
    checkout_env.relay = Relay()
    monkeypatch.setattr(pricing, "relay", lambda: checkout_env.relay)
    run(delivery.save_settings(checkout_env.db, "b1", {"enabled": True, "pickup_address": PICKUP, "pickup_name": "Naya",
                                                       "pickup_phone": "08031234567"}))
    return checkout_env


def order_row(env, url):
    token = url.rsplit("/", 1)[1]
    return run(env.db[ORDERS].find_one({"public_token": token}))


def test_the_customer_pays_chowdecks_price_for_their_address_plus_uris_margin_not_the_shops_fixed_fee(env):
    _, _, url = start(env, delivery={"method": "delivery", "address": "", "fee": 4000})
    opt = env.get(url).json()["delivery_options"][0]
    assert opt["by_distance"] and opt["from"] == "Lekki Phase 1, Lagos" and opt["fee"] == 0, "no price until there is an address"
    got = details(env, url)
    assert env.relay.calls == [(PICKUP, ADA["address"])], "priced from the shop's pickup address to the customer's"
    assert got["fees_total"] == 165_000, "Chowdeck's ₦1,500 plus Uri's 10%, never the shop's ₦4,000"
    assert got["total"] == 4_500_000 + 165_000
    assert got["delivery_options"][0]["fee"] == 165_000
    assert place(env, url).status_code == 200


def test_the_price_check_shows_from_where_to_where_and_is_kept_for_the_same_address(env):
    env.relay.prices = {"9 Bode Thomas Street, Surulere, Lagos": 270_000}
    _, _, url = start(env, delivery={"method": "delivery", "address": ""})
    res = env.post(f"{url}/delivery-price", json={"address": "9 Bode Thomas Street, Surulere, Lagos"})
    assert res.status_code == 200, res.text
    assert res.json() == {"price": 297_000, "from": "Lekki Phase 1, Lagos", "to": "9 Bode Thomas Street, Surulere, Lagos"}
    assert "4 Admiralty Road" not in res.text, "the shop's house number is never shown"
    details(env, url, address="9  Bode Thomas Street, Surulere, Lagos ")
    assert len(env.relay.calls) == 1, "saving the address just priced asks Chowdeck again for nothing"
    assert order_row(env, url)["fees_total"] == 297_000


def test_a_farther_address_costs_more_and_changing_it_prices_it_again(env):
    env.relay.prices = {"Near, Lekki, Lagos": 100_000, "Far away, Ikorodu, Lagos": 400_000}
    _, _, url = start(env, delivery={"method": "delivery", "address": ""})
    assert details(env, url, address="Near, Lekki, Lagos")["fees_total"] == 110_000
    assert details(env, url, address="Far away, Ikorodu, Lagos")["fees_total"] == 440_000
    run(business.save(env.db, "b1", {"delivery": {"pickup": "4 Admiralty Road, 9 to 6"}}))
    assert details(env, url, method="pickup", address="")["fees_total"] == 0
    assert details(env, url, address="Far away, Ikorodu, Lagos")["fees_total"] == 440_000, "back to delivery: the same price"
    assert len(env.relay.calls) == 2


def test_an_address_chowdeck_cant_find_is_marked_on_the_box_and_nothing_is_saved(env):
    env.relay = Relay(error=ChowdeckError("Address not found", 422))
    _, _, url = start(env, delivery={"method": "delivery", "address": ""})
    res = env.put(f"{url}/details", json={**ADA, "address": "Somewhere"})
    assert res.status_code == 422
    assert res.json()["detail"]["fields"]["address"] == "We couldn't find that address. Add the street, area and city."
    assert not order_row(env, url).get("details_at")


def test_chowdeck_being_down_asks_the_customer_to_try_again(env):
    env.relay = Relay(error=ChowdeckError("Couldn't reach Chowdeck", 0))
    _, _, url = start(env, delivery={"method": "delivery", "address": ""})
    res = env.post(f"{url}/delivery-price", json={"address": "12 Admiralty Way, Lekki"})
    assert res.status_code == 503 and "Try again" in res.json()["detail"]["message"]


def test_one_order_page_cant_ask_chowdeck_without_end(env):
    _, _, url = start(env, delivery={"method": "delivery", "address": ""})
    for n in range(pricing.MOST_QUOTES):
        assert env.post(f"{url}/delivery-price", json={"address": f"{n} Admiralty Way, Lekki"}).status_code == 200
    res = env.post(f"{url}/delivery-price", json={"address": "99 Admiralty Way, Lekki"})
    assert res.status_code == 429 and len(env.relay.calls) == pricing.MOST_QUOTES


def test_a_chat_order_already_confirmed_gets_its_delivery_price_when_the_address_is_added(env):
    shoe, order, url = start(env, delivery={"method": "delivery", "address": ""})
    assert env.post(f"/orders/{order['id']}/confirm", json={"customer_accepted": True}).status_code == 200
    got = details(env, url)
    assert got["fees_total"] == 165_000 and got["due_amount"] == 4_665_000


def test_a_shop_without_chowdeck_delivery_keeps_its_own_fee(env):
    run(delivery.save_settings(env.db, "b1", {"enabled": False}))
    _, _, url = start(env, delivery={"method": "delivery", "address": "", "fee": 2500})
    assert "by_distance" not in env.get(url).json()["delivery_options"][0]
    assert details(env, url)["fees_total"] == 250_000 and env.relay.calls == []
    assert env.post(f"{url}/delivery-price", json={"address": "12 Admiralty Way"}).status_code == 409


def test_jane_never_quotes_a_typed_delivery_fee_when_delivery_is_priced_by_distance(env):
    run(business.save(env.db, "b1", {"delivery": {"areas": "All of Lagos", "fees": "₦4,000 anywhere in Lagos"}}))
    said = " ".join(s["text"] for s in business.sources(run(business.for_customers(env.db, "b1")), "Naya Hair"))
    assert "4,000" not in said and "All of Lagos" in said
    assert "distance" in said and "Never say or guess a delivery price" in said


def test_the_area_shown_never_includes_the_house_number():
    assert pricing.area("4 Admiralty Road, Lekki Phase 1, Lagos") == "Lekki Phase 1, Lagos"
    assert pricing.area("Lekki, Lagos") == "Lagos"
    assert pricing.area("Ikeja") == "Ikeja"
