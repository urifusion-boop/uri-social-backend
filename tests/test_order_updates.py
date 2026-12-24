"""After the sale: the steps a customer sees, one message a step, returns from their page, and updates once
WhatsApp's 24 hours are over."""
from datetime import timedelta

import pytest
from bson import ObjectId

from app.agents.checkout.router import settings_router
from app.agents.inbox import order_flow, whatsapp
from app.agents.inbox.entities import CHANNEL_ACCOUNTS, CONVERSATIONS, now
from app.agents.orders import service, updates
from tests.test_checkout import env, orders_env, start, details, place  # noqa: F401
from tests.test_orders import _paid_order, customer_got, draft, item
from tests.test_orders_scenarios import get, run


@pytest.fixture(autouse=True)
def shop(env, monkeypatch):
    env.app.include_router(settings_router)
    env.mail = []

    async def mail(to_email, subject, html_body, reply_to=None):
        env.mail.append((to_email, subject, html_body))
        return True
    monkeypatch.setattr("app.services.EmailService.email_service.send_raw_email", mail)


@pytest.fixture()
def meta(monkeypatch):
    """Meta's side: what it holds for this account, what it was asked, and what it delivered."""
    class Meta:
        templates, calls, sent, refuse = {}, [], [], False
    m = Meta()
    m.templates, m.calls, m.sent = {}, [], []

    async def call(client, method, path, token, **kw):
        m.calls.append((method, path))
        if m.refuse:
            raise whatsapp.WhatsAppConnectError("(#200) You do not have permission", status=403)
        if method == "GET":
            return {"data": [{"name": n, "language": "en", "status": s, "category": "UTILITY"} for n, s in m.templates.items()]}
        m.templates[kw["json"]["name"]] = "PENDING"
        m.last = kw["json"]
        return {"id": "1", "status": "PENDING", "category": "UTILITY"}

    async def send(account, to, name, language, params=None, link_end=""):
        m.sent.append((to, name, params, link_end))
        return f"wamid{len(m.sent)}"
    monkeypatch.setattr(whatsapp, "_call", call)
    monkeypatch.setattr(whatsapp, "send_template", send)
    return m


def connect(env):
    run(env.db[CHANNEL_ACCOUNTS].insert_one({"_id": ObjectId(), "workspace_id": "b1", "platform": "whatsapp", "waba_id": "77",
                                             "access_token": "t", "external_account_id": "p1", "display_phone_number": "+234 800"}))


def chat(env, hours=6, platform="whatsapp", **over):
    acc = run(env.db[CHANNEL_ACCOUNTS].find_one({"platform": platform})) or {"_id": ObjectId()}
    doc = {"_id": ObjectId(), "workspace_id": "b1", "kind": "dm", "platform": platform, "channel_account_id": str(acc["_id"]),
           "external_thread_id": "2348030000000", "status": "open", "reply_window_expires_at": now() + timedelta(hours=hours), **over}
    run(env.db[CONVERSATIONS].insert_one(doc))
    return str(doc["_id"])


def bought(env, conv="", qty=1, items=1, **over):
    ids = [item(env, name=f"Shoe {i}", sku=f"S{i}{ObjectId()}", initial_quantity=5)["id"] for i in range(items)]
    body = {"items": [{"catalog_item_id": i, "quantity": qty} for i in ids], **({"source": "onebox", "source_ref": conv} if conv else {}), **over}
    order = env.post("/orders", json=body).json()
    env.post(f"/orders/{order['id']}/confirm", json={"customer_accepted": True})
    assert env.post(f"/orders/{order['id']}/payments", json={"amount": order["total"]}).status_code == 200
    return order


def step(env, order, status, **body):
    return env.post(f"/orders/{order['id']}/next-step", json={"status": status, **body})


def page(env, order):
    return env.get(f"/checkout/{order['public_token']}").json()


def done_steps(env, order):
    return [s["label"] for s in page(env, order)["progress"] if s["done"]]


def notes(env, order):
    return env.get(f"/orders/{order['id']}/notifications").json()["notifications"]


# ── the steps ────────────────────────────────────────────────────────────────

def test_the_customer_sees_each_step_as_the_team_takes_it(env):
    order = bought(env)
    assert done_steps(env, order) == ["Order placed", "Payment confirmed"]
    for status, label in (("packed", "Packed"), ("on_the_way", "On the way"), ("fulfilled", "Delivered")):
        assert get(env, order["id"])["next_step"] == status
        assert step(env, order, status, note="Musa, 0801 111 2222" if status == "on_the_way" else "").status_code == 200
        got = page(env, order)
        last = [s for s in got["progress"] if s["done"]][-1]
        assert last["label"] == label and last["at"]
        assert ("Musa" in got["delivery_note"]) is (status == "on_the_way")
    assert get(env, order["id"])["status"] == "in_progress", "delivered, waiting for the customer to say so"
    customer_got(env, order["id"])
    final = get(env, order["id"])
    assert final["status"] == "completed" and final["next_step"] == ""
    assert step(env, order, "fulfilled").status_code == 409


def test_a_pickup_order_and_an_unpaid_one(env):
    order = bought(env, delivery={"method": "pickup"})
    step(env, order, "packed")
    assert done_steps(env, order)[-1] == "Ready to pick up" and get(env, order["id"])["next_step"] == "fulfilled"
    shoe = item(env, sku="U")
    unpaid = draft(env, shoe["id"])
    env.post(f"/orders/{unpaid['id']}/confirm", json={"customer_accepted": True})
    assert step(env, unpaid, "packed").status_code == 200
    assert step(env, unpaid, "fulfilled").status_code == 409, "never delivered before it is paid"


def test_one_message_a_step_however_many_items_and_a_stale_tab_cannot_go_back(env, monkeypatch):
    sent = []

    async def transport(conv, account, text):
        sent.append(text)
        return f"m{len(sent)}"
    monkeypatch.setattr(service, "_transport", transport)
    order = bought(env, chat(env), items=3)
    sent.clear()
    step(env, order, "packed")
    step(env, order, "packed")
    step(env, order, "on_the_way", note="Musa, 0801")
    assert step(env, order, "packed").status_code == 409
    assert len(sent) == 2 and "packed" in sent[0] and "on its way" in sent[1] and "Musa, 0801" in sent[1]
    step(env, order, "delivery_failed")
    step(env, order, "on_the_way")
    assert len(sent) == 4 and "on its way" in sent[3], "a second try is news again"
    lines = get(env, order["id"])["lines"]
    env.post(f"/orders/{order['id']}/fulfilments", json={"line_id": lines[0]["id"], "status": "fulfilled"})
    assert len(sent) == 4, "one item of three is not a complete order"
    assert get(env, order["id"])["next_step"] == "fulfilled"
    step(env, order, "fulfilled")
    assert len(sent) == 5 and "marked delivered. Did you get it?" in sent[4]


def test_the_rest_of_a_part_delivered_order_keeps_moving(env):
    order = bought(env, items=2)
    first = get(env, order["id"])["lines"][0]["id"]
    env.post(f"/orders/{order['id']}/fulfilments", json={"line_id": first, "status": "fulfilled"})
    seen = []
    while nxt := get(env, order["id"])["next_step"]:
        seen.append(nxt)
        assert len(seen) < 5 and step(env, order, nxt).status_code == 200
    assert seen == ["packed", "on_the_way", "fulfilled"] and get(env, order["id"])["status"] == "in_progress"
    assert customer_got(env, order["id"])["status"] == "completed"


# ── returns ──────────────────────────────────────────────────────────────────

def ask(env, order, **over):
    body = {"line_id": get(env, order["id"])["lines"][0]["id"], "quantity": 1, "reason": "damaged", **over}
    return env.post(f"/checkout/{order['public_token']}/returns", json=body)


def test_a_customer_asks_for_a_return_and_sees_the_answer_on_the_same_page(env):
    order = bought(env, chat(env), qty=2)
    assert ask(env, order).status_code == 409, "nothing to return before it arrives"
    step(env, order, "fulfilled")
    line = get(env, order["id"])["lines"][0]["id"]
    assert page(env, order)["returnable"] == {line: 2}
    env.alerts.clear()
    got = ask(env, order, note="The sole came off").json()
    assert got["my_returns"][0]["status"] == "requested" and "sole" in got["my_returns"][0]["reason"] and got["returnable"] == {line: 1}
    assert len(env.alerts) == 1 and order["order_number"] in env.alerts[0][0]
    assert env.get("/orders").json()["orders"][0]["return_asked"] is True
    rid = got["my_returns"][0]["id"]
    env.post(f"/orders/returns/{rid}/approve", json={"note": "Our rider will come on Friday."})
    mine = page(env, order)["my_returns"][0]
    assert mine["status"] == "approved" and mine["note"] == "Our rider will come on Friday."
    assert "Friday" in notes(env, order)[-1]["text"] and "approved" in notes(env, order)[-1]["text"]
    assert env.get("/orders").json()["orders"][0]["return_asked"] is False


def test_what_a_return_refuses(env):
    order = bought(env)
    step(env, order, "fulfilled")
    assert ask(env, order, line_id="nope").status_code == 404
    assert ask(env, order, reason="because").json()["detail"]["fields"] == {"reason": "Choose a reason"}
    assert ask(env, order, reason="other").json()["detail"]["fields"] == {"note": "Say what's wrong"}
    for qty in (0, 2, "1", True):
        assert ask(env, order, quantity=qty).status_code == 422
    rid = ask(env, order).json()["my_returns"][0]["id"]
    assert ask(env, order).status_code == 409
    assert env.post(f"/orders/returns/{rid}/reject", json={}).status_code == 422, "saying no needs a reason"
    env.post(f"/orders/returns/{rid}/reject", json={"note": "Worn"})
    assert ask(env, order).status_code == 409, "after a no, the chat is the place to ask"


def test_a_service_cannot_be_sent_back(env):
    made = item(env, item_type="service", availability_type="manual", initial_quantity=None, sku="SV")
    order = draft(env, made["id"])
    run(env.db.orders.update_one({"_id": order["id"]}, {"$set": {"status": "completed", "lines.0.fulfilment_status": "fulfilled"}}))
    assert page(env, order)["returnable"] == {} and ask(env, order).status_code == 409


# ── after 24 hours ───────────────────────────────────────────────────────────

def test_turning_it_on_submits_each_message_once_and_only_an_owner_can(env, meta, monkeypatch):
    assert env.put("/checkout-settings/order-updates", json={"on": True}).status_code == 409, "no WhatsApp yet"
    connect(env)
    before = env.get("/checkout-settings/order-updates").json()
    assert before["connected"] and not before["on"] and {u["state"] for u in before["updates"]} == {"not_sent"}
    assert not [c for c in meta.calls if c[0] == "POST"], "looking never submits anything"
    got = env.put("/checkout-settings/order-updates", json={"on": True}).json()
    assert got["on"] and {u["state"] for u in got["updates"]} == {"waiting"} and len(meta.templates) == len(updates.TEMPLATES)
    assert meta.last["category"] == "UTILITY" and meta.last["components"][1]["buttons"][0]["url"] == "https://shop.test/order/?t={{1}}"
    posts = len([c for c in meta.calls if c[0] == "POST"])
    env.put("/checkout-settings/order-updates", json={"on": True})
    assert len([c for c in meta.calls if c[0] == "POST"]) == posts
    env.who["agency_id"] = "a1"
    async def staff(user, agency, db):
        return False
    monkeypatch.setattr("app.services.AgencyService.AgencyService.is_agency_admin", staff)
    assert env.put("/checkout-settings/order-updates", json={"on": False}).status_code == 403


def test_if_meta_refuses_it_says_so_and_stays_off(env, meta):
    connect(env)
    meta.refuse = True
    got = env.put("/checkout-settings/order-updates", json={"on": True}).json()
    assert got["on"] is False and "Reconnect WhatsApp" in got["problem"]


def test_every_message_is_one_meta_can_take():
    for key, text in updates.TEMPLATES.items():
        assert not text.startswith("{{") and not text.rstrip(".").endswith("}}") or key == "refund_sent", key
        assert "—" not in text and len(text) < 400
        n = text.count("{{")
        assert all("{{%d}}" % i in text for i in range(1, n + 1))


def test_a_quiet_whatsapp_chat_gets_the_approved_message_with_the_order_button(env, meta):
    connect(env)
    order = bought(env, chat(env, -5), customer={"name": "Ada  Obi", "email": "ada@x.com"})
    step(env, order, "packed")
    assert meta.sent == [] and notes(env, order)[-1]["result"] == "sent:email", "not switched on: it goes by email"
    env.put("/checkout-settings/order-updates", json={"on": True})
    env.mail.clear()
    meta.templates = {k: "APPROVED" for k in meta.templates}
    env.get("/checkout-settings/order-updates")
    step(env, order, "on_the_way", note="Musa")
    step(env, order, "on_the_way")
    assert meta.sent == [("2348030000000", updates.template_name("on_the_way"), ["Ada", order["order_number"]], order["public_token"])]
    assert notes(env, order)[-1]["result"] == "sent" and env.mail == []


def test_waiting_for_approval_or_switched_off_falls_back_and_an_open_chat_never_needs_it(env, meta, monkeypatch):
    connect(env)
    env.put("/checkout-settings/order-updates", json={"on": True})
    order = bought(env, chat(env, -5))
    step(env, order, "packed")
    assert meta.sent == [] and notes(env, order)[-1]["result"] == "not_sent:window_closed", "no email on file: the team sees it wasn't sent"
    meta.templates = {k: "APPROVED" for k in meta.templates}
    env.get("/checkout-settings/order-updates")
    env.put("/checkout-settings/order-updates", json={"on": False})
    step(env, order, "on_the_way")
    assert meta.sent == []
    env.put("/checkout-settings/order-updates", json={"on": True})
    said = []

    async def transport(conv, account, text):
        said.append(text)
        return f"m{len(said)}"
    monkeypatch.setattr(service, "_transport", transport)
    step(env, bought(env, chat(env, 5)), "packed")
    assert meta.sent == [] and "packed" in said[-1]


def test_instagram_goes_by_email_and_never_says_reply_here(env, meta):
    order = bought(env, chat(env, -5, "instagram"), customer={"name": "Ada", "email": "ada@x.com"})
    step(env, order, "fulfilled")
    to, subject, body = env.mail[-1]
    assert to == "ada@x.com" and order["order_number"] in subject and order["public_token"] in body
    assert "Did you get it?" in body and "just tell us here" not in body and "Reply here" not in body


# ── Jane ─────────────────────────────────────────────────────────────────────

def test_jane_knows_where_a_paid_order_is_and_leaves_returns_to_the_team(env):
    conv = chat(env)
    order = bought(env, conv)
    step(env, order, "on_the_way", note="Musa, 0801")

    async def llm(system, user):
        return {"intent": "none", "items": []}

    def says(text):
        msg = {"id": "1", "direction": "inbound", "text": text, "received_at": now()}
        return run(order_flow.step(env.db, "b1", {"_id": ObjectId(conv)}, conv, text, [msg], "m", llm))
    got = says("Where is my package?")[0]
    assert "on the way to them" in got["text"] and "Musa, 0801" in got["text"] and order["public_token"] in got["checkout_link"]
    assert says("My order never reach oh")
    assert not says("Do you sell bags?")
    step(env, order, "fulfilled")
    assert "Never approve or promise" in says("it came broken, I want a refund")[0]["text"]
