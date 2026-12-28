"""Instagram and Messenger buyers choose where later updates go: the shop's WhatsApp, email, or (Messenger) the chat."""
from app.agents.inbox.entities import CONVERSATIONS, MESSAGES
from app.agents.orders import updates
from app.agents.orders.models import ORDERS
from bson import ObjectId

from tests.test_checkout import ADA, env, orders_env, start  # noqa: F401
from tests.test_orders import item
from tests.test_order_updates import bought, chat, connect, meta, notes, shop, step  # noqa: F401
from tests.test_orders_scenarios import run


def opened(env, platform, whatsapp=True):
    if whatsapp:
        connect(env)
    conv = chat(env, 5, platform)
    shoe = item(env, sku=f"S{ObjectId()}")
    _, order, url = start(env, shoe=shoe, source="onebox", source_ref=conv, customer={"name": "Ada", "channel": platform})
    return order, url


def chose(env, order, via):
    """As the order page saves it: a shop typing in an order can't set it."""
    run(env.db[ORDERS].update_one({"_id": order["id"]}, {"$set": {"customer.updates_via": via}}))
    return order


def save(env, url, **over):
    return env.put(f"{url}/details", json={**ADA, **over})


def test_instagram_buyers_choose_whatsapp_or_email(env):
    _, url = opened(env, "instagram")
    got = env.get(url).json()["updates"]
    assert got == {"options": ["whatsapp", "email"], "default": "whatsapp", "channel": "instagram", "chosen": "whatsapp"}
    bad = save(env, url, updates="email")
    assert bad.status_code == 422 and "email" in bad.json()["detail"]["fields"]
    assert save(env, url, updates="email", email="ada@x.com").status_code == 200
    assert env.get(url).json()["updates"]["chosen"] == "email"
    assert save(env, url, updates="sms").status_code == 200 and env.get(url).json()["updates"]["chosen"] == "whatsapp", "no texts yet"


def test_messenger_can_keep_the_chat_and_a_shop_without_whatsapp_offers_email(env):
    _, url = opened(env, "facebook", whatsapp=False)
    assert env.get(url).json()["updates"]["options"] == ["chat", "email"]
    _, ig_url = opened(env, "instagram", whatsapp=False)
    assert env.get(ig_url).json()["updates"] is None and save(env, ig_url).status_code == 200, "only email: nothing to ask, email stays optional"
    _, wa_url = opened(env, "whatsapp", whatsapp=False)
    assert env.get(wa_url).json()["updates"] is None, "a WhatsApp chat carries its own updates"


def test_a_quiet_instagram_chat_sends_the_update_to_the_customers_whatsapp(env, meta):
    connect(env)
    env.put("/checkout-settings/order-updates", json={"on": True})
    meta.templates = {k: "APPROVED" for k in meta.templates}
    env.get("/checkout-settings/order-updates")
    order = chose(env, bought(env, chat(env, -5, "instagram"), customer={"name": "Ada Obi", "phone": "0803 555 0142", "channel": "instagram", "email": "ada@x.com"}), "whatsapp")
    env.mail.clear()
    meta.sent.clear()
    step(env, order, "on_the_way")
    assert meta.sent == [("2348035550142", updates.template_name("on_the_way"), ["Ada", order["order_number"]], order["public_token"])]
    assert notes(env, order)[-1]["result"] == "sent:whatsapp" and env.mail == []
    wa = run(env.db[CONVERSATIONS].find_one({"platform": "whatsapp", "external_thread_id": "2348035550142"}))
    assert wa and wa["started_for_order"] == order["id"]
    assert run(env.db[MESSAGES].count_documents({"conversation_id": str(wa["_id"])})) == 1, "the team sees it in Onebox"
    step(env, order, "fulfilled")
    assert len(run(env.db[CONVERSATIONS].find({"external_thread_id": "2348035550142"}).to_list(5))) == 1, "one WhatsApp chat per customer"


def test_nothing_approved_yet_falls_back_to_email_and_email_choice_skips_whatsapp(env, meta):
    connect(env)
    order = chose(env, bought(env, chat(env, -5, "instagram"), customer={"name": "Ada", "phone": "08035550142", "channel": "instagram", "email": "ada@x.com"}), "whatsapp")
    step(env, order, "packed")
    assert meta.sent == [] and notes(env, order)[-1]["result"] == "sent:email"
    env.put("/checkout-settings/order-updates", json={"on": True})
    meta.templates = {k: "APPROVED" for k in meta.templates}
    env.get("/checkout-settings/order-updates")
    other = chose(env, bought(env, chat(env, -5, "instagram"), customer={"name": "Ada", "phone": "08035550142", "channel": "instagram", "email": "ada@x.com"}), "email")
    step(env, other, "packed")
    assert meta.sent == [] and notes(env, other)[-1]["result"] == "sent:email"


def test_an_open_instagram_chat_still_gets_it_in_the_chat(env, meta, monkeypatch):
    from app.agents.orders import service
    said = []

    async def transport(conv, account, text):
        said.append(text)
        return f"m{len(said)}"
    monkeypatch.setattr(service, "_transport", transport)
    connect(env)
    order = chose(env, bought(env, chat(env, 5, "instagram"), customer={"name": "Ada", "phone": "08035550142", "channel": "instagram"}), "whatsapp")
    step(env, order, "packed")
    assert meta.sent == [] and "packed" in said[-1]
