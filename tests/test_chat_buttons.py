"""Buying by tapping in the chat, discount codes, cancelling from the order page, and photos with a return."""
import io

import pytest
from bson import ObjectId

from app.agents.checkout import chat_buttons, codes
from app.agents.inbox import agent, meta_transport, pictures, rich, whatsapp
from app.agents.inbox.entities import CONVERSATIONS, MESSAGES, now
from app.agents.inbox.ingest import parse_meta_event
from app.agents.inbox.send import ProviderTimeout, send_reply
from app.agents.orders.models import ORDERS
from tests.test_checkout import bank, details, env, orders_env, place, start  # noqa: F401
from tests.test_order_updates import ask, bought, chat, connect, meta, page, shop, step  # noqa: F401
from tests.test_orders import item, stock_of
from app.agents.catalog.models import utcnow
from tests.test_orders_scenarios import get, run

LINK = "https://shop.test/order/?t=abc_-1"


# ── what goes out ────────────────────────────────────────────────────────────

def test_a_message_that_ends_with_the_order_link_becomes_a_button():
    text = f"Your total is ₦5,000. You can finish here:\n{LINK}"
    card = rich.whatsapp(text, {"link_label": "Check out"})
    assert card["type"] == "cta_url" and card["body"]["text"].endswith("finish here:") and "http" not in card["body"]["text"]
    assert card["action"]["parameters"] == {"display_text": "Check out", "url": LINK}
    assert rich.meta("facebook", text, {})["attachment"]["payload"]["buttons"][0]["title"] == "See your order"
    assert rich.meta("instagram", text, {}) is None, "Instagram's website hides those, so the link stays in the words"
    # Still plain words when there's no order/shop link to lift out, or it can't fit a button's body.
    for plain in ("Hello", "x" * 1100 + "\n" + LINK, "See https://shop.test/other?t=1"):
        assert rich.whatsapp(plain, {}) is None


def test_a_link_anywhere_in_the_message_becomes_a_button_never_raw_text():
    """A customer must never see a raw link. Wherever Jane puts it — even with a question after it — it is
    lifted into a button and the words around it are kept (prod: 'Add them to your order here: <link>
    Which tissue would you like?')."""
    shop = "https://shop.test/shop/?s=F0krfrX8"
    text = (f"For 1 each, these are available:\nFresh Tomatoes, ₦20\nRosa Tissue, ₦20\n"
            f"Add them to your order here:\n{shop}\nWhich tissue would you like?")
    card = rich.whatsapp(text, {})
    assert card["type"] == "cta_url" and card["action"]["parameters"]["url"] == shop
    assert "http" not in card["body"]["text"]
    assert "Fresh Tomatoes" in card["body"]["text"] and "Which tissue would you like?" in card["body"]["text"]
    # A message that is only a link still goes out as a button, never as raw text.
    bare = rich.whatsapp(shop, {})
    assert bare["type"] == "cta_url" and "http" not in bare["body"]["text"]
    # Facebook gets the same button treatment.
    assert rich.meta("facebook", text, {})["attachment"]["payload"]["template_type"] == "button"


def test_a_message_that_ends_with_the_shop_link_becomes_a_see_all_button():
    # Buy/browse: name a few items, then end with the shop link so it is a tappable button, not bare text.
    shop_link = "https://shop.test/shop/?s=zYd9-tok"
    text = f"We've got Classic Hoodie (₦15,000) and Logo Tee (₦6,000). See everything here:\n{shop_link}"
    card = rich.whatsapp(text, {})
    assert card["type"] == "cta_url" and "http" not in card["body"]["text"]
    assert card["action"]["parameters"] == {"display_text": "See all items", "url": shop_link}
    assert rich.meta("facebook", text, {})["attachment"]["payload"]["buttons"][0]["title"] == "See all items"
    # A filtered shop link (…&q=…) is still recognised, and a given label still wins.
    filtered = "Silver ones:\nhttps://shop.test/shop/?s=tok&q=silver%20watch"
    assert rich.whatsapp(filtered, {})["action"]["parameters"]["url"].endswith("q=silver%20watch")
    assert rich.whatsapp(text, {"link_label": "Browse shop"})["action"]["parameters"]["display_text"] == "Browse shop"


def test_whatsapps_limits_are_kept():
    rows = [(f"uri:buy:i:{n}", "A very long option name that goes on", "₦1") for n in range(14)]
    card = rich.whatsapp("x", {"choices": {"body": "Which?", "button": "Choose", "rows": rows}})
    got = card["action"]["sections"][0]["rows"]
    assert len(got) == 10 and all(len(r["title"]) <= 24 for r in got)
    assert len(rich.meta("instagram", "x", {"replies": rows and [(i, t) for i, t, _ in rows]})["quick_replies"]) == 13


def test_when_whatsapp_refuses_the_button_the_words_still_go_but_never_twice(monkeypatch):
    sent = []

    async def refuse(account, payload):
        sent.append(payload["type"])
        if payload["type"] == "interactive":
            raise Exception("WhatsApp rejected the message")
        return "m1"
    monkeypatch.setattr(whatsapp, "_send", refuse)
    assert run(whatsapp.send_text({}, "1", f"Here:\n{LINK}")) == "m1" and sent == ["interactive", "text"]

    async def silent(account, payload):
        sent.append(payload["type"])
        raise ProviderTimeout("no answer")
    monkeypatch.setattr(whatsapp, "_send", silent)
    sent.clear()
    with pytest.raises(ProviderTimeout):
        run(whatsapp.send_text({}, "1", f"Here:\n{LINK}"))
    assert sent == ["interactive"]


# ── what comes in ────────────────────────────────────────────────────────────

def test_only_our_own_buttons_are_recognised():
    def wa(kind, **reply):
        return parse_meta_event({"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "messages", "value": {
            "metadata": {"phone_number_id": "P"}, "messages": [{"from": "1", "id": "w", "type": "interactive", "interactive": {kind: reply}}]}}]}]})[0]
    assert wa("button_reply", id="uri:buy:a1", title="Buy now")["button"] == "uri:buy:a1"
    assert wa("list_reply", id="uri:add:a1:v1", title="14 inch")["text"] == "14 inch"
    assert wa("button_reply", id="someone-else", title="Hi")["button"] == ""
    ig = parse_meta_event({"object": "instagram", "entry": [{"id": "9", "messaging": [{"sender": {"id": "5"}, "message": {
        "mid": "m", "text": "Buy now", "quick_reply": {"payload": "uri:buy:a1"}}}]}]})[0]
    assert ig["button"] == "uri:buy:a1" and ig["text"] == "Buy now"


# ── photos with buttons ──────────────────────────────────────────────────────

@pytest.fixture()
def out(env, monkeypatch):
    """Everything sent, as (kind, what)."""
    sent = []

    async def ready(db, url):
        return url

    async def photo(conv, account, url, caption="", buttons=None):
        sent.append(("photo", caption, [t for _, t in buttons or []]))
        return f"p{len(sent)}"

    async def words(conv, account, text):
        sent.append(("text", text, conv.get("_extras") or {}))
        return f"t{len(sent)}"
    monkeypatch.setattr(pictures, "sendable_url", ready)
    monkeypatch.setattr(pictures, "send_picture", photo)
    monkeypatch.setattr(meta_transport, "meta_transport", words)
    env.sent, env.words = sent, words
    return env


def show(env, cid, *items):
    pics = [{"item_id": i["id"], "name": i["name"], "url": "https://x/a.jpg", "caption": f"{i['name']} · ₦45,000"} for i in items]
    return run(send_reply(env.db, "b1", cid, "Here it is.", f"k{ObjectId()}", "u1", env.words, account={}, pictures=pics))


def test_buy_buttons_go_under_the_photo_or_right_after_it(out):
    one, two = item(out, sku="A"), item(out, sku="B", name="Silk Bonnet")
    show(out, chat(out), one)
    assert out.sent[1] == ("photo", f"{one['name']} · ₦45,000", ["Buy now", "Add to bag"])
    out.sent.clear()
    show(out, chat(out, platform="instagram"), one)
    assert [x[0] for x in out.sent] == ["text", "photo", "text"] and out.sent[1][2] == []
    assert out.sent[2][2]["replies"] == [(f"uri:buy:{one['id']}", "Buy now"), (f"uri:add:{one['id']}", "Add to bag")]
    out.sent.clear()
    show(out, chat(out, platform="facebook"), one, two)
    assert [t for _, t in out.sent[-1][2]["replies"]] == [one["name"], "Silk Bonnet"]


def test_no_buttons_when_it_cannot_be_bought_or_they_are_off(out):
    gone, linked = item(out, sku="A", initial_quantity=0), item(out, sku="B", order_via="link", order_link="https://x/buy")
    fine = item(out, sku="C")
    show(out, chat(out), gone, linked)
    assert all(x[2] == [] for x in out.sent if x[0] == "photo")
    assert out.put("/checkout-settings/selling", json={"buttons": False}).json()["buttons"] is False
    out.sent.clear()
    show(out, chat(out), fine)
    assert out.sent[1][2] == []


# ── tapping them ─────────────────────────────────────────────────────────────

def tap(env, cid, button, title="Buy now"):
    mid = ObjectId()
    run(env.db[MESSAGES].insert_one({"_id": mid, "workspace_id": "b1", "conversation_id": cid, "direction": "inbound", "text": title,
                                     "button": button, "received_at": now()}))

    async def no_ai(*a, **k):
        raise AssertionError("a tap never uses the AI")
    got = run(agent.process_inbound(env.db, "b1", cid, str(mid), no_ai, env.words))
    return got, mid


def bag(env, cid):
    return run(env.db[ORDERS].find({"source_ref": cid}).to_list(9))


@pytest.mark.payment_fee
def test_the_bag_message_gives_what_the_items_come_to_and_never_a_fee(out):
    """The processing fee is a line in the order page's totals, never something the chat spells out."""
    shoe, cid = item(out, initial_quantity=5), chat(out)
    tap(out, cid, f"uri:buy:{shoe['id']}")
    order, = bag(out, cid)
    assert order["payment_fee"] > 0 and order["total"] > 4_500_000, "the shop lets customers pay the fee"
    text = out.sent[-1][1]
    assert "That's ₦45,000." in text and "fee" not in text.lower()
    assert f"₦{order['total'] // 100:,}" not in text, "the total with the fee shows only on the order page"


def test_buy_now_makes_the_bag_and_sends_the_checkout_button(out):
    shoe, cid = item(out, initial_quantity=5), chat(out)
    got, mid = tap(out, cid, f"uri:buy:{shoe['id']}")
    assert got["status"] == "button"
    order, = bag(out, cid)
    assert order["status"] == "awaiting_customer" and order["total"] == 4_500_000
    kind, text, extras = out.sent[-1]
    assert "₦45,000" in text and "http" not in text, "the confirmation is clean; the link comes when they tap Check out"
    assert [i for i, _ in extras["replies"]] == [chat_buttons.MORE, chat_buttons.VIEW, chat_buttons.PAY]
    assert stock_of(out, shoe["id"])["reserved"] == 0, "nothing is held until they place it"
    tap(out, cid, f"uri:buy:{shoe['id']}")
    assert bag(out, cid)[0]["lines"][0]["quantity"] == 1, "tapping Buy now again doesn't buy two"
    tap(out, cid, f"uri:add:{shoe['id']}")
    bonnet = item(out, sku="B", name="Silk Bonnet", price=6000)
    tap(out, cid, f"uri:add:{bonnet['id']}")
    order, = bag(out, cid)
    assert [x["quantity"] for x in order["lines"]] == [2, 1] and order["total"] == 9_600_000 and "3 items, ₦96,000" in out.sent[-1][1]
    run(agent.process_inbound(out.db, "b1", cid, str(mid), None, out.words))
    assert len(bag(out, cid)) == 1, "the same tap handled twice changes nothing"


def test_the_bag_menu_lets_a_customer_browse_view_and_check_out(out):
    """After something is in the bag, the customer can keep shopping entirely by tapping: add more, look in
    the bag, check out, or open the full shop — and every onward link is a button, never raw text."""
    shoe, cid = item(out, initial_quantity=5), chat(out)
    tap(out, cid, f"uri:add:{shoe['id']}")
    assert [i for i, _ in out.sent[-1][2]["replies"]] == [chat_buttons.MORE, chat_buttons.VIEW, chat_buttons.PAY]
    order, = bag(out, cid)
    # Check out → the order link, as a button
    tap(out, cid, chat_buttons.PAY, "Check out")
    _, text, extras = out.sent[-1]
    assert order["public_token"] in text and extras["link_label"] == "Check out"
    # View bag → the lines and total, with a way to keep shopping or check out
    tap(out, cid, chat_buttons.VIEW, "View bag")
    _, text, extras = out.sent[-1]
    assert shoe["name"] in text and "₦45,000" in text
    assert [i for i, _ in extras["replies"]] == [chat_buttons.MORE, chat_buttons.PAY]
    # Add more → a list of products to tap, ending with "See all items"
    tap(out, cid, chat_buttons.MORE, "Add more")
    rows = out.sent[-1][2]["choices"]["rows"]
    assert rows[0][0] == f"uri:add:{shoe['id']}" and rows[-1][0] == chat_buttons.SHOP
    # See all items → the full shop page, as a button (the refined UI the brand already has)
    tap(out, cid, chat_buttons.SHOP, "See all items")
    _, text, extras = out.sent[-1]
    assert "/shop/?s=" in text and extras["link_label"] == "See all items"


def test_the_menu_on_an_empty_bag_points_back_to_shopping(out):
    cid = chat(out)
    conv = run(out.db[CONVERSATIONS].find_one({"_id": ObjectId(cid)}))
    for which in (chat_buttons.VIEW, chat_buttons.PAY):
        run(chat_buttons.handle(out.db, conv, {"_id": ObjectId(), "button": which}, out.words))
        assert "empty" in out.sent[-1][1].lower()
        assert [i for i, _ in out.sent[-1][2]["replies"]] == [chat_buttons.MORE, chat_buttons.SHOP]


def test_an_item_with_options_asks_which_one_first(out):
    shoe, cid = item(out, sku="V", initial_quantity=None), chat(out)
    for size, qty in (("40", 2), ("41", 0), ("42", 1)):
        res = out.post(f"/catalog/items/{shoe['id']}/variants", json={"name": size, "attributes": {"size": size}, "price": 50000, "initial_quantity": qty, "sku": f"V{size}"})
        assert res.status_code == 201, res.text
    tap(out, cid, f"uri:buy:{shoe['id']}")
    rows = out.sent[-1][2]["choices"]["rows"]
    assert [r[1] for r in rows] == ["40", "42"] and bag(out, cid) == [] and "40, ₦50,000" in out.sent[-1][1]
    tap(out, cid, rows[1][0], "42")
    assert bag(out, cid)[0]["lines"][0]["snapshot"]["variant"] == "42"


def test_sold_out_unknown_and_personal_chats(out):
    shoe, cid = item(out, initial_quantity=0), chat(out)
    tap(out, cid, f"uri:buy:{shoe['id']}")
    assert "sold out" in out.sent[-1][1] and bag(out, cid) == []
    tap(out, cid, "uri:buy:nothere")
    assert "isn't for sale" in out.sent[-1][1]
    conv = run(out.db[CONVERSATIONS].find_one({"_id": ObjectId(cid)}))
    for odd in ("uri:buy", "uri:pay:x", "uri:buy:a:b:c", "uri:buy:$ne", ""):
        assert run(chat_buttons.handle(out.db, conv, {"_id": ObjectId(), "button": odd}, out.words)) is None


# ── discount codes ───────────────────────────────────────────────────────────

def code(env, name="NAYA5", **over):
    res = env.post("/checkout-settings/codes", json={"code": name, "kind": "percent", "value": 10, **over})
    assert res.status_code == 201, res.text
    return res.json()


def use(env, url, name):
    return env.put(f"{url}/code", json={"code": name})


def test_a_code_follows_the_bag_and_comes_off_again(env):
    code(env)
    _, order, url = start(env, qty=2)
    got = use(env, url, " naya-5 ").json()
    assert got["discount_total"] == 900_000 and got["total"] == 8_100_000 and got["code"]["amount"] == 900_000
    line = got["lines"][0]["id"]
    got = env.patch(f"{url}/lines", json={"lines": [{"id": line, "quantity": 1}]}).json()
    assert got["total"] == 4_050_000
    env.post(f"/orders/{order['id']}/adjustments", json={"kind": "discount", "amount": 100_000, "reason": "regular"})
    assert env.get(url).json()["discount_total"] == 100_000 + 440_000, "the shop's own discount is kept beside it"
    got = use(env, url, "").json()
    assert got["code"] is None and got["discount_total"] == 100_000
    use(env, url, "NAYA5")
    details(env, url)
    assert place(env, url).json()["total"] == 3_960_000
    assert env.get("/checkout-settings/selling").json()["codes"][0]["used"] == 1
    assert use(env, url, "").status_code == 409, "not after it's placed"


def test_codes_that_cannot_be_used_say_why(env):
    code(env, "OLD", ends_on="2020-01-01")
    code(env, "BIG", kind="amount", value=1000, min_total=50000)
    code(env, "ONE", max_uses=1)
    code(env, "MINE", once=True)
    _, _, url = start(env)
    for name, words in (("NOPE", "isn't right"), ("OLD", "has ended")):
        res = use(env, url, name)
        assert res.status_code == 422 and words in res.json()["detail"]["fields"]["code"]
    got = use(env, url, "BIG").json()
    assert got["code"] == {"code": "BIG", "amount": 0, "min_total": 5_000_000} and got["total"] == 4_500_000
    for name in ("ONE", "MINE"):
        _, _, first = start(env, shoe=item(env, sku=name))
        assert use(env, first, name).status_code == 200
        details(env, first)
        assert place(env, first).status_code == 200
    assert "used up" in use(env, url, "ONE").text
    details(env, url)
    assert "already used" in use(env, url, "MINE").text
    assert env.post("/checkout-settings/codes", json={"code": "ONE", "kind": "percent", "value": 5}).status_code == 409
    for bad in ({"value": 0}, {"value": 101}, {"kind": "free"}, {"code": "a!"}, {"ends_on": "soon"}, {"value": True}):
        assert env.post("/checkout-settings/codes", json={"code": "NEW", "kind": "percent", "value": 5, **bad}).status_code == 400, bad


def test_a_code_turned_off_before_placing_shows_the_new_total_first(env):
    code(env)
    _, _, url = start(env)
    use(env, url, "NAYA5")
    details(env, url)
    env.patch("/checkout-settings/codes/NAYA5", json={"on": False})
    res = place(env, url)
    assert res.status_code == 409 and "taken off" in res.json()["detail"]["message"]
    got = env.get(url).json()
    assert got["code"] is None and got["total"] == 4_500_000 and place(env, url).status_code == 200


def test_guessing_codes_stops(env):
    _, _, url = start(env)
    for n in range(codes.MOST_TRIES):
        use(env, url, f"GUESS{n}")
    assert use(env, url, "GUESSX").status_code == 429


def test_a_code_for_the_whole_price_still_places(env):
    code(env, "FREE", value=100)
    _, _, url = start(env)
    use(env, url, "FREE")
    details(env, url)
    got = place(env, url).json()
    assert got["payment_status"] == "paid" and got["due_amount"] == 0


# ── cancelling ───────────────────────────────────────────────────────────────

def cancel(env, url, reason="mistake"):
    return env.post(f"{url}/cancel", json={"reason": reason})


def test_an_unpaid_order_closes_at_once_and_the_stock_comes_back(env):
    shoe, order, url = start(env)
    details(env, url)
    place(env, url)
    assert env.get(url).json()["cancel"] == "now" and cancel(env, url, "why").status_code == 422
    assert cancel(env, url).json()["status"] == "cancelled" and stock_of(env, shoe["id"])["reserved"] == 0
    assert cancel(env, url).json()["status"] == "cancelled"


def test_a_paid_order_asks_the_shop_which_can_say_no_or_yes(env):
    order = bought(env, chat(env))
    url = f"/checkout/{order['public_token']}"
    assert page(env, order)["cancel"] == "ask"
    env.alerts.clear()
    got = cancel(env, url).json()
    assert got["status"] == "confirmed" and got["cancel_request"]["status"] == "asked" and got["cancel"] == ""
    cancel(env, url)
    assert len(env.alerts) == 1 and "wants to cancel" in env.alerts[0][0]
    assert env.post(f"/orders/{order['id']}/keep", json={"note": "It's already been cut to size."}).status_code == 200
    got = page(env, order)
    assert got["cancel_request"]["status"] == "declined" and "cut to size" in got["cancel_request"]["note"]
    said = env.get(f"/orders/{order['id']}/notifications").json()["notifications"][-1]["text"]
    assert "still going ahead" in said and "cut to size" in said
    assert env.post(f"/orders/{order['id']}/keep", json={"note": "Again"}).status_code == 409
    cancel(env, url)
    env.post(f"/orders/{order['id']}/cancel", json={"reason": "ok"})
    got = page(env, order)
    assert got["status"] == "cancelled" and got["cancel_request"] is None and get(env, order["id"])["refund_due"]


def test_answering_the_cancel_request_takes_the_chat_note_off(env):
    for answer in ("keep", "cancel"):
        order = bought(env, chat(env))
        url = f"/checkout/{order['public_token']}"
        cancel(env, url)
        conv = run(env.db[CONVERSATIONS].find_one({"_id": ObjectId(order["source_ref"])}))
        number = get(env, order["id"])["order_number"]
        assert conv["needs_human"] and conv["handoff_reason"].startswith(f"{number}: the customer wants to cancel")
        if answer == "keep":
            assert env.post(f"/orders/{order['id']}/keep", json={}).status_code == 422, "a reason is needed"
            assert env.post(f"/orders/{order['id']}/keep", json={"note": "On its way"}).status_code == 200
        else:
            assert env.post(f"/orders/{order['id']}/cancel", json={"reason": "ok"}).status_code == 200
        conv = run(env.db[CONVERSATIONS].find_one({"_id": ObjectId(order["source_ref"])}))
        assert conv["needs_human"] is False and conv["handoff_reason"] == ""


def test_a_note_about_something_else_stays_when_the_order_is_cancelled(env):
    order = bought(env, chat(env))
    cid = ObjectId(order["source_ref"])
    run(env.db[CONVERSATIONS].update_one({"_id": cid}, {"$set": {"needs_human": True, "handoff_reason": "Ambiguous price"}}))
    assert env.post(f"/orders/{order['id']}/cancel", json={"reason": "ok"}).status_code == 200
    conv = run(env.db[CONVERSATIONS].find_one({"_id": cid}))
    assert conv["needs_human"] is True and conv["handoff_reason"] == "Ambiguous price"


def test_too_late_once_the_rider_has_it_and_a_claimed_payment_is_never_dropped(env):
    order = bought(env)
    step(env, order, "on_the_way")
    assert page(env, order)["cancel"] == "" and cancel(env, f"/checkout/{order['public_token']}").status_code == 409
    bank(env)
    _, _, url = start(env, shoe=item(env, sku="C"))
    details(env, url)
    place(env, url)
    # "I've paid" is gone, but an order that said so before keeps being treated as maybe paid
    token = url.rsplit("/", 1)[1]
    run(env.db["orders"].update_one({"public_token": token}, {"$set": {"payment_claimed_at": utcnow()}}))
    assert cancel(env, url).json()["status"] == "confirmed"


# ── photos with a return ─────────────────────────────────────────────────────

def jpeg():
    from PIL import Image
    img, buf = Image.new("RGB", (40, 30), "red"), io.BytesIO()
    exif = Image.Exif()
    exif[0x010F] = "SecretPhone"
    img.save(buf, "JPEG", exif=exif)
    return buf.getvalue()


def test_photos_go_with_the_return_without_what_the_phone_hid_in_them(env, monkeypatch):
    kept = []

    async def upload(data, folder="", resource_type="image", public_id=None):
        kept.append(data)
        return f"https://cdn.test/{len(kept)}.jpg"
    monkeypatch.setattr("app.utils.s3_upload.upload_bytes", upload)
    order, other = bought(env, chat(env)), bought(env, chat(env))
    url = f"/checkout/{order['public_token']}"

    def send(u=url, data=None):
        return env.post(f"{u}/photos", files={"file": ("a.jpg", data or jpeg(), "image/jpeg")})
    assert send().status_code == 409, "nothing to return yet"
    step(env, order, "fulfilled")
    step(env, other, "fulfilled")
    assert send(data=b"not a photo").status_code == 422
    one = send().json()["id"]
    theirs = send(f"/checkout/{other['public_token']}").json()["id"]
    assert b"SecretPhone" in jpeg() and b"SecretPhone" not in kept[0]
    env.alerts.clear()
    assert ask(env, order, photos=[one, one, theirs, "x"], wants="exchange").status_code == 201
    saved = env.get(f"/orders/{order['id']}/returns").json()["returns"][0]
    assert saved["photos"] == ["https://cdn.test/1.jpg"] and saved["wants"] == "exchange"
    assert "exchange" in env.alerts[0][1] and "Photos attached" in env.alerts[0][1]
    assert page(env, order)["my_returns"][0]["photos"] == [], "a forwarded link doesn't show them"
