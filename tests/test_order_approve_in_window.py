"""Items set to "You confirm each order first": the shop says yes (or no) from the order window.

Staging, 23 Dec 2026: a customer placed an order for such an item, the order page said "has to confirm this first.
Don't pay yet, you'll get a message", the Orders tab said "Queued", and the only Approve button was under
Products & Services, Reservations. Approving there sent the customer nothing."""
from tests.test_orders import draft, env, item  # noqa: F401  (env is the fixture)


def _held_order(client):
    braces = item(client, name="Braces", sku="BR-1", price=5000, initial_quantity=9, requires_confirmation=True)
    order = draft(client, braces["id"])
    res = client.post(f"/orders/{order['id']}/confirm", json={"customer_accepted": True})
    assert res.status_code == 200, res.text
    return client.get(f"/orders/{order['id']}").json()


def test_the_order_window_says_what_is_waiting_for_the_shop(env):
    order = _held_order(env)
    assert [w["name"] for w in order["waiting_for_ok"]] == ["Braces"]
    plain = draft(env, item(env, name="Necklace", sku="N-1")["id"])
    env.post(f"/orders/{plain['id']}/confirm", json={"customer_accepted": True})
    assert env.get(f"/orders/{plain['id']}").json()["waiting_for_ok"] == []


def test_approve_frees_payment_and_tells_the_customer(env):
    order = _held_order(env)
    res = env.post(f"/orders/{order['id']}/approve")
    assert res.status_code == 200, res.text
    after = env.get(f"/orders/{order['id']}").json()
    assert after["waiting_for_ok"] == [] and after["status"] == "confirmed"
    notes = env.get(f"/orders/{order['id']}/notifications").json()
    said = " ".join(n["text"] for n in (notes.get("notifications") if isinstance(notes, dict) else notes))
    assert "is confirmed" in said and order["order_number"] in said
    assert env.post(f"/orders/{order['id']}/approve").status_code == 409, "nothing left to approve"


def test_decline_cancels_and_gives_the_item_back(env):
    order = _held_order(env)
    item_id = order["lines"][0]["catalog_item_id"]
    res = env.post(f"/orders/{order['id']}/decline", json={"reason": "Out of this size"})
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "cancelled"
    assert env.get(f"/catalog/items/{item_id}").json()["stock"]["available"] == 9
