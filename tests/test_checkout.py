"""The customer's checkout page: no account, no trusted prices, nothing private shown to a forwarded link."""
from datetime import timedelta

import pytest
from bson import ObjectId

from app.agents.checkout import links, service as checkout
from app.agents.checkout.router import router as checkout_router
from app.agents.inbox import business, order_flow
from app.agents.inbox.entities import CONVERSATIONS
from app.agents.orders import service
from tests.test_orders import draft, env as orders_env, item, stock_of  # noqa: F401
from tests.test_orders_scenarios import get, run

ADA = {"name": "Ada Obi", "phone": "0803 555 0142", "email": "", "method": "delivery", "address": "12 Admiralty Way, Lekki", "landmark": "Blue gate"}


@pytest.fixture()
def env(orders_env, monkeypatch):
    orders_env.app.include_router(checkout_router)
    monkeypatch.setattr(links.settings, "WEB_APP_URL", "https://shop.test/")
    alerts = []

    async def bell(db, ws, conv, title, message, also_email=None, email=True):
        alerts.append((title, message))
    monkeypatch.setattr("app.agents.inbox.agent.notify_needs_reply", bell)
    orders_env.alerts = alerts
    return orders_env


def bank(env, **over):
    run(business.save(env.db, "b1", {"payments": {"methods": [{"type": "bank", "bank_name": "GTBank", "account_name": "Naya Hair",
                                                             "account_number": "0123456789", "currency": "NGN", **over}]}}))


def start(env, qty=1, shoe=None, **over):
    shoe = shoe or item(env)
    order = draft(env, shoe["id"], qty, **over)
    return shoe, order, f"/checkout/{order['public_token']}"


def details(env, url, **over):
    res = env.put(f"{url}/details", json={**ADA, **over})
    assert res.status_code == 200, res.text
    return res.json()


def place(env, url, total=None):
    total = env.get(url).json()["total"] if total is None else total
    return env.post(f"{url}/place", json={"expected_total": total})


# ── opening it ───────────────────────────────────────────────────────────────

def test_the_link_opens_without_an_account_and_shows_the_live_bag(env):
    run(env.db.brand_profiles.insert_one({"brand_id": "b1", "brand_name": "Naya Hair", "logo_url": "https://x/logo.png"}))
    shoe, order, url = start(env, shoe=item(env, images=["https://x/shoe.jpg"]))
    env.who.clear()
    res = env.get(url)
    got = res.json()
    assert res.headers["cache-control"] == "no-store"
    assert got["shop"] == {"name": "Naya Hair", "logo": "https://x/logo.png", "color": ""} and got["total"] == 4_500_000
    assert got["lines"][0]["image"] == "https://x/shoe.jpg" and got["lines"][0]["max_quantity"] == 2 and got["can_place"]
    assert not {"business_id", "internal_notes", "public_token", "checkout_key"} & set(got)
    assert env.get("/checkout/nope").status_code == 404


def test_someone_the_link_was_forwarded_to_never_sees_the_address_or_number(env):
    _, order, url = start(env)
    key = details(env, url)["key"]
    mine = env.get(url, headers={"X-Checkout-Key": key}).json()
    assert mine["mine"] and mine["customer"]["phone"] == ADA["phone"] and mine["delivery"]["address"] == ADA["address"]
    for headers in ({}, {"X-Checkout-Key": "guess"}):
        body = env.get(url, headers=headers).text
        assert "Admiralty" not in body and "0803" not in body and "Obi" not in body and "Blue gate" not in body
    assert "checkout_key" not in env.get(f"/orders/{order['id']}").json()
    assert "Admiralty" not in env.get(f"/orders/public/{order['public_token']}").text


# ── the bag ──────────────────────────────────────────────────────────────────

def test_quantities_change_and_the_last_item_out_closes_the_order(env):
    shoe, dunk = item(env), item(env, name="Dunk", sku="D", price=1000)
    order = env.post("/orders", json={"items": [{"catalog_item_id": shoe["id"], "quantity": 1}, {"catalog_item_id": dunk["id"], "quantity": 1}]}).json()
    url, (a, b) = f"/checkout/{order['public_token']}", [x["id"] for x in order["lines"]]
    assert env.patch(f"{url}/lines", json={"lines": [{"id": a, "quantity": 2}]}).json()["total"] == 9_100_000
    assert env.patch(f"{url}/lines", json={"lines": [{"id": b, "quantity": 0}]}).json()["total"] == 9_000_000
    for bad in (-1, 51, 1.5, "2", True):
        assert env.patch(f"{url}/lines", json={"lines": [{"id": a, "quantity": bad}]}).status_code == 400
    assert env.patch(f"{url}/lines", json={"lines": [{"id": "x", "quantity": 1}]}).status_code == 404
    assert env.patch(f"{url}/lines", json={"lines": [{"id": a, "quantity": 0}]}).json()["status"] == "cancelled"


def test_the_browser_can_never_set_a_price(env):
    _, order, url = start(env)
    env.patch(f"{url}/lines", json={"lines": [{"id": order["lines"][0]["id"], "quantity": 1, "unit_amount": 1, "line_total": 1}]})
    assert env.get(url).json()["total"] == 4_500_000


def test_sold_out_and_too_many_are_said_before_anyone_pays(env):
    shoe, order, url = start(env, qty=2)
    other = draft(env, shoe["id"], 1)
    env.post(f"/orders/{other['id']}/confirm", json={"customer_accepted": True})
    got = env.get(url).json()
    assert got["lines"][0]["problem"] == "not_enough" and got["lines"][0]["max_quantity"] == 1 and not got["can_place"]
    details(env, url)
    res = place(env, url)
    assert res.status_code == 409 and get(env, order["id"])["status"] == "draft"
    env.patch(f"{url}/lines", json={"lines": [{"id": order["lines"][0]["id"], "quantity": 1}]})
    assert place(env, url).status_code == 200 and stock_of(env, shoe["id"])["available"] == 0


# ── details ──────────────────────────────────────────────────────────────────

def test_missing_details_are_named_box_by_box(env):
    _, _, url = start(env)
    res = env.put(f"{url}/details", json={"name": "A", "phone": "0803", "email": "ada@", "method": "delivery", "address": "x"})
    assert res.status_code == 422 and set(res.json()["detail"]["fields"]) == {"name", "phone", "email", "address"}
    assert "method" in env.put(f"{url}/details", json={**ADA, "method": "teleport"}).json()["detail"]["fields"]
    assert place(env, url).status_code == 422, "nothing is placed without details"


def test_pickup_is_always_offered_and_drops_the_delivery_fee(env):
    """A customer can ALWAYS choose to collect from the vendor — pickup is there in every case, even before the
    shop sets anything, because a vendor that delivers still has a point the order leaves from."""
    _, _, url = start(env, delivery={"method": "delivery", "address": "", "fee": 2500})
    opts = env.get(url).json()["delivery_options"]
    assert [o["method"] for o in opts] == ["delivery", "pickup"]
    assert next(o for o in opts if o["method"] == "pickup")["where"] == "At the shop"
    # Choosing pickup drops the delivery fee; going back to delivery brings it back.
    assert details(env, url, method="pickup", address="")["total"] == 4_500_000
    assert details(env, url)["total"] == 4_750_000, "going back to delivery brings the fee back"
    # When the shop types a pickup address, that's what the customer is shown.
    run(business.save(env.db, "b1", {"delivery": {"pickup": "18 Herbert Macaulay Way, 9 to 6"}}))
    where = next(o for o in env.get(url).json()["delivery_options"] if o["method"] == "pickup")["where"]
    assert where == "18 Herbert Macaulay Way, 9 to 6"


def test_pickup_shows_the_shops_hours_as_choosable_times(env):
    """Pickup is there from the start; once the shop sets its hours, those become choosable pickup times."""
    from app.agents.checkout import pickup
    _, _, url = start(env, delivery={"method": "delivery", "address": "", "fee": 2500})
    pick = next(o for o in env.get(url).json()["delivery_options"] if o["method"] == "pickup")
    assert pick["fee"] == 0 and not pick.get("times")    # offered, free, no set times yet
    run(pickup.save(env.db, "b1", {"days": [0, 1, 2, 3, 4], "from": "09:00", "to": "18:00"}, "owner"))
    pick = next(o for o in env.get(url).json()["delivery_options"] if o["method"] == "pickup")
    assert pick["times"], "the shop's hours become choosable pickup times"


def test_things_that_are_not_delivered_need_no_address(env):
    guide = item(env, name="Guide", sku="G", item_type="digital", availability_type="unlimited", initial_quantity=None)
    _, _, url = start(env, shoe=guide)
    got = env.get(url).json()
    assert got["delivery_options"] == [] and not got["needs_address"]
    details(env, url, method="", address="")
    assert place(env, url).status_code == 200


# ── placing it ───────────────────────────────────────────────────────────────

def test_the_shops_own_bank_account_is_never_offered(env):
    """Every payment goes through Squad: saved bank details stay in the shop's settings but customers never see them."""
    bank(env)
    shoe, order, url = start(env)
    details(env, url)
    done = place(env, url).json()
    assert done["status"] == "confirmed" and done["pay"]["methods"] == [] and done["pay"]["note"] == "" and done["pay"]["reference"] == ""
    assert done["pay"]["state"] == "unavailable", "no Squad payouts yet, so there is no way to pay"
    again = place(env, url)
    full = get(env, order["id"])
    assert again.status_code == 200 and full["payments"] == [] and full["paid_amount"] == 0 and full["delivery"]["address"] == ADA["address"]


def test_a_new_price_is_shown_before_it_is_agreed(env):
    shoe, order, url = start(env)
    details(env, url)
    env.patch(f"/catalog/items/{shoe['id']}", json={"price": 50000})
    seen = env.get(url).json()
    assert seen["total"] == 5_000_000 and seen["lines"][0]["was_amount"] == 4_500_000
    res = place(env, url, 4_500_000)
    assert res.status_code == 409 and res.json()["detail"]["reason"] == "price_changed" and get(env, order["id"])["status"] == "draft"
    assert place(env, url, 5_000_000).json()["total"] == 5_000_000


def test_without_online_payments_the_page_says_the_shop_cant_take_payment_yet(env):
    _, order, url = start(env)
    details(env, url)
    assert place(env, url).json()["pay"]["state"] == "unavailable"
    assert get(env, order["id"])["payments"] == []


def test_an_account_in_another_currency_is_not_offered(env):
    bank(env, currency="USD")
    _, _, url = start(env)
    details(env, url)
    assert place(env, url).json()["pay"]["methods"] == []


def test_nobody_pays_for_something_the_shop_still_has_to_approve(env):
    bank(env)
    cake = item(env, name="Cake", sku="C", requires_confirmation=True)
    _, order, url = start(env, shoe=cake)
    details(env, url)
    pay = place(env, url).json()["pay"]
    assert pay["state"] == "shop_first" and pay["methods"] == [] and get(env, order["id"])["payments"] == []


def test_a_price_quoted_by_the_shop_is_the_price_paid(env):
    gown = item(env, name="Gown", sku="Q", pricing_model="quote", price=None, item_type="made_to_order", initial_quantity=None)
    order = env.post("/orders", json={"items": [{"catalog_item_id": gown["id"], "quantity": 1}]}).json()
    url = f"/checkout/{order['public_token']}"
    assert env.get(url).json()["lines"][0]["problem"] == "needs_quote"
    env.post(f"/orders/{order['id']}/quote", json={"line_id": order["lines"][0]["id"], "unit_price": 120000})
    details(env, url)
    done = place(env, url)
    assert done.status_code == 200 and done.json()["total"] == 12_000_000


def test_i_have_paid_is_gone_and_never_marks_it_paid(env):
    bank(env)
    _, order, url = start(env)
    details(env, url)
    place(env, url)
    res = env.post(f"{url}/payment-sent")
    assert res.status_code == 410 and res.json()["detail"]["reason"] == "no_claim"
    full = get(env, order["id"])
    assert full["payment_status"] != "paid" and full["paid_amount"] == 0 and not full.get("payment_claimed_at")
    assert "payment_claimed" not in [e["type"] for e in env.get(f"/orders/{order['id']}/events").json()["events"]]
    assert not [t for t, _ in env.alerts if t.startswith("Payment sent")]


def test_an_order_that_said_i_have_paid_before_keeps_saying_so(env):
    _, order, url = start(env)
    details(env, url)
    place(env, url)
    run(env.db.orders.update_one({"_id": order["id"]}, {"$set": {"payment_claimed_at": service.utcnow()}}))
    assert env.get(url).json()["pay"]["state"] == "claimed"


def test_a_placed_order_cannot_be_changed_from_the_page(env):
    _, order, url = start(env)
    details(env, url)
    place(env, url)
    assert env.patch(f"{url}/lines", json={"lines": [{"id": order["lines"][0]["id"], "quantity": 2}]}).status_code == 409
    assert env.put(f"{url}/details", json={**ADA, "address": "Somewhere else entirely"}).status_code == 409


def test_a_customer_who_said_yes_in_the_chat_can_still_add_their_address(env):
    _, order, url = start(env)
    env.post(f"/orders/{order['id']}/confirm", json={"customer_accepted": True})
    assert env.get(url).json()["details_editable"]
    details(env, url)
    assert get(env, order["id"])["delivery"]["address"] == ADA["address"] and not env.get(url).json()["details_editable"]


def test_two_changes_at_once_never_overwrite_each_other(env):
    _, order, url = start(env)
    stale = run(service.get_by_token(env.db, order["public_token"]))
    env.patch(f"{url}/lines", json={"lines": [{"id": order["lines"][0]["id"], "quantity": 2}]})
    with pytest.raises(checkout.CheckoutError) as e:
        run(checkout._save(env.db, stale, {"lines": []}, ("draft",)))
    assert e.value.reason == "changed" and len(get(env, order["id"])["lines"]) == 1


def test_a_service_needs_a_time_that_is_still_free(env):
    soon = (service.utcnow() + timedelta(days=2)).replace(hour=10, minute=0, second=0, microsecond=0)
    fit = item(env, name="Install", sku="I", item_type="capacity", availability_type="capacity", initial_quantity=None)
    res = env.post(f"/catalog/items/{fit['id']}/slots", json={"start_at": soon.isoformat(), "end_at": (soon + timedelta(hours=2)).isoformat(), "total": 1})
    assert res.status_code in (200, 201), res.text
    _, order, url = start(env, shoe=fit)
    line = env.get(url).json()["lines"][0]
    assert line["problem"] == "pick_time" and len(line["slots"]) == 1
    picked = env.patch(f"{url}/lines", json={"lines": [{"id": line["id"], "start_at": line["slots"][0]["start_at"]}]}).json()
    assert picked["can_place"] and picked["lines"][0]["start_at"]
    details(env, url, method="", address="")
    assert place(env, url).status_code == 200
    _, late, late_url = start(env, shoe=fit)
    got = env.patch(f"{late_url}/lines", json={"lines": [{"id": late["lines"][0]["id"], "start_at": line["slots"][0]["start_at"]}]})
    assert got.status_code == 409


# ── the chat around it ───────────────────────────────────────────────────────

def chat(env):
    cid = ObjectId()
    run(env.db[CONVERSATIONS].insert_one({"_id": cid, "workspace_id": "b1", "platform": "instagram", "kind": "dm", "display_name": "Ada"}))
    return str(cid)


def test_the_team_is_told_when_it_is_placed(env):
    bank(env)
    cid = chat(env)
    _, _, url = start(env, source_ref=cid)
    details(env, url)
    place(env, url)
    assert [t for t, _ in env.alerts] == ["New order ORD-00001"]
    assert "payout account" in env.alerts[0][1], "no Squad payouts: the team is told how to start taking payments"
    assert run(env.db[CONVERSATIONS].find_one({}))["needs_human"]
    note = next(n for n in run(env.db.order_notifications.find({}).to_list(9)) if n["kind"] == "confirmed")
    assert "https://shop.test/order/?t=" in note["text"] and "payment details shortly" not in note["text"]


def test_an_old_link_leads_to_the_order_that_replaced_it(env):
    cid = chat(env)
    shoe, old, url = start(env, source_ref=cid)
    env.post(f"/orders/{old['id']}/cancel", json={"reason": "changed"})
    assert env.get(url).json()["newer"] == ""
    new = draft(env, shoe["id"], source_ref=cid)
    assert env.get(url).json()["newer"] == new["public_token"]
    assert [o["id"] for o in env.get(f"/orders?source_ref={cid}").json()["orders"]] == [new["id"], old["id"]]


def test_jane_adds_the_real_link_and_never_a_retyped_one(env):
    order = {"public_token": "abc-123"}
    src = [{"text": "x"}, order_flow._source("ORDER SUMMARY", link=links.checkout_link(order))]
    real = "https://shop.test/order/?t=abc-123"
    assert links.add_link("That's 45,000 in total.", src) == f"That's 45,000 in total.\n\n{real}"
    assert links.add_link("Pay here: https://shop.test/order/?t=abd-124", src).count("http") == 1
    assert links.add_link("Hello", [{"text": "x"}]) == "Hello" and links.add_link("", src) == ""


def test_no_web_address_means_no_link(env, monkeypatch):
    monkeypatch.setattr(links.settings, "WEB_APP_URL", "")
    assert links.checkout_link({"public_token": "abc"}) == ""


def test_brand_colour_picks_the_first_dark_enough_hex():
    # A deep brand colour themes the public pages; a pale one is skipped so white text stays readable.
    assert checkout._brand_color(["#C2185B"]) == "#c2185b"
    assert checkout._brand_color(["#FFFEF2", "#C2185B"]) == "#c2185b"   # skip near-white, take the real one
    assert checkout._brand_color(["#03a"]) == "#0033aa"                 # 3-digit hex expands
    assert checkout._brand_color(["nope", "#1B7F3B"]) == "#1b7f3b"      # ignore junk
    assert checkout._brand_color(["#FFFEF2", "#EEEEEE"]) == ""          # all too light: no theme
    assert checkout._brand_color([]) == "" and checkout._brand_color(None) == ""
