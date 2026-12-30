"""The shop page: customers look through everything a business sells and add it to their order, from the chat's own
link or from the order page. Photos, descriptions, options and prices; never how many are left."""
import pytest
from bson import ObjectId

from app.agents.checkout import shop
from app.agents.checkout.router import shop_router
from app.agents.inbox import agent
from app.agents.inbox.entities import CONVERSATIONS
from app.agents.orders.models import ORDERS
from tests.test_checkout import env as checkout_env, orders_env, start  # noqa: F401
from tests.test_orders import item
from tests.test_orders_scenarios import run


@pytest.fixture()
def env(checkout_env):
    checkout_env.app.include_router(shop_router)
    shop._indexed = False
    return checkout_env


def chat(env, platform="whatsapp"):
    conv = {"_id": ObjectId(), "workspace_id": "b1", "platform": platform, "kind": "dm", "display_name": "Ada Obi"}
    run(env.db[CONVERSATIONS].insert_one(conv))
    url = run(shop.link_for(env.db, conv))
    return conv, url.rsplit("s=", 1)[1]


def wig(env, **over):
    return item(env, **{"name": "Bone straight wig", "description": "22 inch, soft and full", "price": 45000, "sku": "W1",
                        "initial_quantity": 3, "images": ["https://img.test/wig.jpg"], **over})


def test_each_chat_has_its_own_lasting_link_on_the_shop_site(env):
    conv, token = chat(env)
    again = run(env.db[CONVERSATIONS].find_one({"_id": conv["_id"]}))
    assert run(shop.link_for(env.db, again)) == f"https://shop.test/shop/?s={token}"
    other, token2 = chat(env)
    assert token2 != token


def test_the_page_shows_photo_description_and_price_but_never_how_many_are_left(env):
    wig(env)
    _, token = chat(env)
    res = env.get(f"/shop/{token}")
    assert res.status_code == 200, res.text
    got = res.json()
    one = got["items"][0]
    assert {k: one[k] for k in ("name", "description", "image", "price", "currency", "sold_out")} == {
        "name": "Bone straight wig", "description": "22 inch, soft and full", "image": "https://img.test/wig.jpg",
        "price": 4_500_000, "currency": "NGN", "sold_out": False}
    for word in ("quantity", "available", "on_hand", "stock"):
        assert word not in str(got["items"]), f"no {word} on the shop page"
    assert got["bag"]["count"] == 0 and got["shop"]["name"]


def test_sold_out_items_show_last_and_cant_be_added(env):
    gone = wig(env, name="Kinky curls", sku="K1", initial_quantity=0)
    wig(env)
    _, token = chat(env)
    items = env.get(f"/shop/{token}").json()["items"]
    assert [i["name"] for i in items] == ["Bone straight wig", "Kinky curls"] and items[1]["sold_out"]
    res = env.post(f"/shop/{token}/items", json={"item_id": gone["id"], "quantity": 1})
    assert res.status_code == 409 and "sold out" in res.json()["detail"]["message"]


def test_adding_from_the_chats_link_fills_that_chats_bag_and_gives_its_order_link(env):
    w = wig(env)
    conv, token = chat(env)
    res = env.post(f"/shop/{token}/items", json={"item_id": w["id"], "quantity": 2, "key": "k1"})
    assert res.status_code == 200, res.text
    bag = res.json()["bag"]
    assert bag["count"] == 2 and bag["items_total"] == 9_000_000 and bag["token"]
    order = run(env.db[ORDERS].find_one({"public_token": bag["token"]}))
    assert order["source_ref"] == str(conv["_id"]) and order["status"] == "awaiting_customer"
    assert order["customer"]["name"] == "Ada Obi" and order["customer"]["channel"] == "whatsapp"
    again = env.post(f"/shop/{token}/items", json={"item_id": w["id"], "quantity": 2, "key": "k1"}).json()["bag"]
    assert again["count"] == 2, "the same tap sent twice adds once"
    more = env.post(f"/shop/{token}/items", json={"item_id": w["id"], "quantity": 1, "key": "k2"}).json()["bag"]
    assert more["count"] == 3 and more["token"] == bag["token"], "into the same bag"
    assert env.get(f"/shop/{token}").json()["bag"]["count"] == 3


def test_an_item_with_options_needs_one_chosen(env):
    w = wig(env, initial_quantity=None)
    for size in ("18", "22"):
        res = env.post(f"/catalog/items/{w['id']}/variants",
                       json={"name": f"{size} inch", "attributes": {"length": size}, "price": 40000 + int(size) * 100,
                             "initial_quantity": 2, "sku": f"W{size}"})
        assert res.status_code == 201, res.text
    _, token = chat(env)
    one = env.get(f"/shop/{token}").json()["items"][0]
    assert [o["name"] for o in one["options"]] == ["18 inch", "22 inch"] and one["price"] == 4_180_000 and one["from_price"]
    assert env.post(f"/shop/{token}/items", json={"item_id": w["id"]}).json()["detail"]["reason"] == "pick_option"
    res = env.post(f"/shop/{token}/items", json={"item_id": w["id"], "variant_id": one["options"][1]["id"]})
    assert res.status_code == 200 and res.json()["bag"]["items_total"] == 4_220_000


def test_the_picker_exposes_colour_and_design_labels_for_filtering(env):
    # the grid picker's filter chips and scoped links come from the vendor's photo labels, a colour
    # attribute and the option names — all surfaced on the listing
    w = wig(env, image_labels={"0": "silver"}, attributes={"colour": "ash"}, initial_quantity=None)
    env.post(f"/catalog/items/{w['id']}/variants",
             json={"name": "Rose gold", "attributes": {"finish": "rose"}, "price": 50000, "initial_quantity": 1, "sku": "RG"})
    _, token = chat(env)
    one = env.get(f"/shop/{token}").json()["items"][0]
    assert "silver" in one["labels"] and "ash" in one["labels"] and "rose gold" in one["labels"]


def test_a_bad_link_or_paused_checkout_says_so(env):
    assert env.get("/shop/nope").status_code == 404
    w = wig(env)
    _, token = chat(env)
    from app.agents.checkout import switches
    run(switches.save(env.db, "b1", {"paused": True}, "u1"))
    assert env.get(f"/shop/{token}").json()["stopped"]
    assert env.post(f"/shop/{token}/items", json={"item_id": w["id"]}).status_code == 409


def test_add_more_items_from_the_order_page_adds_to_that_order(env):
    shoe, order, url = start(env)
    w = wig(env)
    got = env.get(f"{url}/shop").json()
    assert {i["name"] for i in got["items"]} == {"Air Max", "Bone straight wig"} and got["bag"]["count"] == 1
    res = env.post(f"{url}/shop/items", json={"item_id": w["id"], "quantity": 1, "key": "a1"})
    assert res.status_code == 200 and res.json()["bag"]["count"] == 2
    lines = env.get(url).json()["lines"]
    assert [line["name"] for line in lines] == ["Air Max", "Bone straight wig"]
    env.post(f"{url}/shop/items", json={"item_id": shoe["id"], "quantity": 1, "key": "a2"})
    assert [line["quantity"] for line in env.get(url).json()["lines"]] == [2, 1], "the same item adds to its line"


def test_a_placed_order_cant_take_more_items(env):
    _, order, url = start(env)
    assert env.post(f"/orders/{order['id']}/confirm", json={"customer_accepted": True}).status_code == 200
    assert env.get(f"{url}/shop").status_code == 409


def test_jane_gets_the_chats_shop_link_only_when_the_shop_has_items(env):
    conv, _ = chat(env)
    assert run(agent._shop_source(env.db, "b1", conv)) == []
    wig(env)
    fresh = run(env.db[CONVERSATIONS].find_one({"_id": conv["_id"]}))
    got = run(agent._shop_source(env.db, "b1", fresh))
    assert len(got) == 1 and f"https://shop.test/shop/?s={fresh['shop_token']}" in got[0]["text"]


def test_jane_is_told_to_list_the_items_one_per_line_not_packed_together(env):
    wig(env)
    wig(env, name="Red heels", sku="H1", price=30000)
    conv, _ = chat(env)
    fresh = run(env.db[CONVERSATIONS].find_one({"_id": conv["_id"]}))
    text = run(agent._shop_source(env.db, "b1", fresh))[0]["text"]
    # the few-items hint is a line-broken list, never a semicolon-packed run
    assert "\n- Bone straight wig — " in text and "\n- Red heels — " in text
    assert "); " not in text.split("do NOT")[0], "items are not packed as 'Name (price); Name (price)'"
    assert "EACH ON ITS OWN LINE" in text


def test_the_cart_lists_its_lines_for_the_shop_page(env):
    w = wig(env)
    _, token = chat(env)
    env.post(f"/shop/{token}/items", json={"item_id": w["id"], "quantity": 2, "key": "k1"})
    bag = env.get(f"/shop/{token}").json()["bag"]
    assert len(bag["lines"]) == 1
    line = bag["lines"][0]
    assert line["name"] == "Bone straight wig" and line["quantity"] == 2
    assert line["unit_amount"] == 4_500_000 and line["line_total"] == 9_000_000 and line["id"]
    assert line["image"] == "https://img.test/wig.jpg"   # the cart shows the product picture


def test_changing_a_line_quantity_from_the_shop_page(env):
    w = wig(env)
    _, token = chat(env)
    env.post(f"/shop/{token}/items", json={"item_id": w["id"], "quantity": 2, "key": "k1"})
    lid = env.get(f"/shop/{token}").json()["bag"]["lines"][0]["id"]
    bag = env.patch(f"/shop/{token}/items", json={"lines": [{"id": lid, "quantity": 1}]}).json()["bag"]
    assert bag["count"] == 1 and bag["items_total"] == 4_500_000
    gone = env.patch(f"/shop/{token}/items", json={"lines": [{"id": lid, "quantity": 0}]}).json()["bag"]
    assert gone["count"] == 0 and gone["lines"] == [], "quantity 0 takes the line out"


def test_clearing_empties_the_whole_cart(env):
    w = wig(env)
    shoe = wig(env, name="Red heels", sku="H1")
    _, token = chat(env)
    env.post(f"/shop/{token}/items", json={"item_id": w["id"], "quantity": 2, "key": "k1"})
    env.post(f"/shop/{token}/items", json={"item_id": shoe["id"], "quantity": 1, "key": "k2"})
    assert env.get(f"/shop/{token}").json()["bag"]["count"] == 3
    bag = env.delete(f"/shop/{token}/items").json()["bag"]
    assert bag["count"] == 0 and bag["lines"] == [] and bag["token"] == ""
    again = env.post(f"/shop/{token}/items", json={"item_id": w["id"], "quantity": 1, "key": "k3"}).json()["bag"]
    assert again["count"] == 1, "a fresh add starts a new cart"


def test_the_shop_keeps_the_cart_after_the_order_is_placed_and_lets_you_add_more(env):
    """The pain point: add items, reach the pay page (order placed, unpaid), go back to the shop link — the cart
    is still there, and adding more reopens the SAME order instead of starting over."""
    from app.agents.orders import service as orders
    w = wig(env, initial_quantity=5)
    conv, token = chat(env)
    env.post(f"/shop/{token}/items", json={"item_id": w["id"], "quantity": 1, "key": "k1"})
    order = run(env.db[ORDERS].find_one({"source_ref": str(conv["_id"])}))
    run(orders.confirm(env.db, "b1", order["_id"], True, "customer"))        # place it: CONFIRMED, unpaid
    assert run(env.db[ORDERS].find_one({"_id": order["_id"]}))["status"] == "confirmed"

    bag = env.get(f"/shop/{token}").json()["bag"]                            # shop link still shows the cart
    assert bag["count"] == 1 and len(bag["lines"]) == 1

    env.post(f"/shop/{token}/items", json={"item_id": w["id"], "quantity": 1, "key": "k2"})
    after = run(env.db[ORDERS].find_one({"_id": order["_id"]}))
    assert after["status"] == "awaiting_customer"                            # reopened to editable
    assert env.get(f"/shop/{token}").json()["bag"]["count"] == 2             # same order, now two
    assert run(env.db.orders.count_documents({"source_ref": str(conv["_id"])})) == 1


def test_add_more_on_the_order_shows_the_live_cart_and_can_change_or_clear_it(env):
    """"Add more items" uses the same live cart as the shop link: it lists what's in the bag, lets you change a
    quantity and empty it — all on the order's own token."""
    w = wig(env, initial_quantity=9)
    conv, token = chat(env)
    bag = env.post(f"/shop/{token}/items", json={"item_id": w["id"], "quantity": 2, "key": "k1"}).json()["bag"]
    otoken = bag["token"]

    shown = env.get(f"/checkout/{otoken}/shop").json()["bag"]            # the order-page shop shows the cart
    assert shown["count"] == 2 and len(shown["lines"]) == 1
    line = shown["lines"][0]

    changed = env.patch(f"/checkout/{otoken}/shop/items", json={"lines": [{"id": line["id"], "quantity": 5}]}).json()["bag"]
    assert changed["count"] == 5
    assert env.get(f"/shop/{token}").json()["bag"]["count"] == 5         # mirrors the real order

    emptied = env.delete(f"/checkout/{otoken}/shop/items").json()["bag"]
    assert emptied["count"] == 0 and emptied["lines"] == []


def test_reopen_leaves_an_already_editable_order_as_it_is(env):
    from app.agents.orders import service as orders
    w = wig(env)
    conv, token = chat(env)
    env.post(f"/shop/{token}/items", json={"item_id": w["id"], "quantity": 1, "key": "k1"})
    order = run(env.db[ORDERS].find_one({"source_ref": str(conv["_id"])}))
    same = run(orders.reopen(env.db, "b1", order["_id"], "customer"))
    assert same["_id"] == order["_id"] and same["status"] in ("draft", "awaiting_customer")
