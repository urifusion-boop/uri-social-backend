"""Who Jane may reply to: labels, people the business knows, and replies typed on the phone."""
import asyncio
from datetime import timedelta

import pytest
from bson import ObjectId
from fastapi import HTTPException
from mongomock_motor import AsyncMongoMockClient

from app.agents.inbox import agent, ingest, labels, phone_app, workdesk
from app.agents.inbox.entities import CHANNEL_ACCOUNTS, CONVERSATIONS, MESSAGES, RAW_EVENTS, now
from app.agents.inbox.send import SendRefused, send_reply
from app.services import brand_notifier

WS = "brnd_personal_u1"
CTX = {"brand_id": WS, "user_id": "u1"}
NUMBER, GLORIA, STRANGER = "PN1", "2348031234567", "2348099999999"
ANSWER = {"reply": "Hello! How can I help?", "action": "answer", "confidence": 96}


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


@pytest.fixture
def w(monkeypatch):
    db = AsyncMongoMockClient()["labels"]

    class W:
        sent, alerts, asked, n = [], [], [], 0

        async def transport(self, conv, account, text):
            W.sent.append(text)
            return f"out_{len(W.sent)}"

        async def llm(self, system, user):
            W.asked.append((system, user))
            if "You label" in system:
                return {"intent": "purchase", "urgency": "normal", "sentiment": "neutral", "language": "en",
                        "exclusions": [], "confidence": 95}
            return ANSWER

        def message(self, frm, text="Hi dear, how was the party?", ad=""):
            """A customer message the way Meta delivers it, then Jane's turn."""
            W.n += 1
            ev = {"type": "dm", "external_account_id": NUMBER, "external_user_id": frm, "external_thread_id": frm,
                  "display_name": "Gloria", "provider_message_id": f"in_{W.n}", "text": text, "attachments": [],
                  "provider_timestamp": now() - timedelta(seconds=60), "source_ad_id": ad}
            mid = run(ingest.record_event(db, WS, str(self.account), "whatsapp", ev))
            m = run(db[MESSAGES].find_one({"_id": ObjectId(mid)}))
            out = run(agent.process_inbound(db, WS, m["conversation_id"], mid, self.llm, self.transport))
            return out, run(db[CONVERSATIONS].find_one({"_id": ObjectId(m["conversation_id"])}))

        def from_phone(self, field, value):
            async def lookup(db_, number):
                return await db_[CHANNEL_ACCOUNTS].find_one({"external_account_id": number})
            return run(phone_app.apply(db, {"object": "whatsapp_business_account", "entry": [{"changes": [{
                "field": field, "value": {"metadata": {"phone_number_id": NUMBER, "display_phone_number": "2348000000001"},
                                          **value}}]}]}, lookup))

        def prefs(self, **change):
            return run(workdesk.put_prefs(body=change, db=db, brand_ctx=CTX))

        def tag(self, conv, *tags):
            return run(workdesk.update_desk(str(conv["_id"]), body={"tags": list(tags)}, db=db, brand_ctx=CTX))

    async def notify(db_, user, ws, event, title, message, link=None, **k):
        W.alerts.append({"title": title, "message": message})
        return {}
    async def in_app(db_, user, ws, event, title, message, link=None, metadata=None):
        W.bell.append({"title": title, "message": message})
    monkeypatch.setattr(brand_notifier, "notify", notify)
    monkeypatch.setattr(brand_notifier, "notify_in_app", in_app)
    W.sent, W.alerts, W.asked, W.bell = [], [], [], []
    out = W()
    out.db = db
    out.account = run(db[CHANNEL_ACCOUNTS].insert_one({"workspace_id": WS, "platform": "whatsapp",
                                                       "external_account_id": NUMBER, "access_token": "t"})).inserted_id
    run(db[agent.SETTINGS].insert_one({"workspace_id": WS, "auto_reply_enabled": True, "business_hours": {
        "days": {d: True for d in agent._DAY_KEYS}, "open": "00:00", "close": "23:59"}}))
    return out


# ── Labels ───────────────────────────────────────────────────────────────────

def test_personal_gets_nothing_automatic_and_bothers_nobody(w):
    _, conv = w.message(GLORIA)
    assert len(w.sent) == 1                      # unlabelled: Jane answers as she does today
    w.tag(conv, labels.PERSONAL)
    w.asked.clear()
    out, conv = w.message(GLORIA, "are you coming on Sunday?")
    assert out["status"] == "left_to_people" and len(w.sent) == 1
    assert not w.asked and not w.alerts and not conv.get("needs_human")      # not even read by the AI


def test_jane_replies_to_existing_customers_by_default(w):
    """Marking a buyer an existing customer keeps Jane serving them — she answers by default now,
    instead of leaving the chat to a person (decision of 30 Dec 2026)."""
    _, conv = w.message(GLORIA)
    run(w.db[CONVERSATIONS].update_one({"_id": conv["_id"]}, {"$set": {"lead_stage": ""}}))
    w.tag(conv, labels.CLIENTS)
    out, conv = w.message(GLORIA, "please can you check my order")
    assert out["status"] == "auto_sent" and not conv.get("needs_human")


def test_a_business_can_still_turn_jane_off_for_its_clients(w):
    _, conv = w.message(GLORIA)
    w.tag(conv, labels.CLIENTS)
    w.prefs(label_rules=[{"label": labels.CLIENTS, "jane": False}])
    w.message(GLORIA, "please can you check my order")
    out, conv = w.message(GLORIA, "hello?")
    assert out["status"] == "left_to_people" and len(w.sent) == 1 and conv["needs_human"] is True
    # A labelled chat isn't an escalation: the bell, never an email (17 Dec 2026)
    assert not w.alerts and len(w.bell) == 1 and w.bell[0]["title"] == "Gloria sent you a message"
    assert 'They wrote: "please can you check my order"' in w.bell[0]["message"]


def test_jane_can_be_turned_on_for_clients_and_then_never_sells_to_them(w):
    _, conv = w.message(GLORIA)
    run(w.db[CONVERSATIONS].update_one({"_id": conv["_id"]}, {"$set": {"lead_stage": ""}}))
    w.tag(conv, labels.CLIENTS)
    w.prefs(label_rules=[{"label": labels.CLIENTS, "jane": True}])
    w.asked.clear()
    out, conv = w.message(GLORIA, "I want to buy another one")
    assert out["status"] == "auto_sent" and not conv.get("lead_stage")
    assert any("ALREADY a customer" in s for s, _ in w.asked)


def test_personal_can_never_be_turned_on(w):
    p = w.prefs(label_rules=[{"label": "personal", "jane": True}, {"label": "VIP", "jane": False}])
    assert p["label_rules"] == [{"label": "personal", "jane": False}, {"label": "VIP", "jane": False}]
    assert not labels.allows("PERSONAL", [{"label": "Personal", "jane": True}])
    assert labels.allows("Refund", p["label_rules"]) and not labels.allows("vip", p["label_rules"])


def test_no_automatic_message_gets_past_a_label_but_a_person_does(w):
    _, conv = w.message(GLORIA)
    w.tag(conv, labels.PERSONAL)
    args = dict(transport=w.transport, account={})
    for extra in ({}, {"order_update": True}):
        with pytest.raises(SendRefused):
            run(send_reply(w.db, WS, str(conv["_id"]), "auto", f"k{extra}", agent.AGENT_ACTOR, **args, **extra))
    assert run(send_reply(w.db, WS, str(conv["_id"]), "from me", "k2", "u1", **args))["delivery"] == "accepted"
    w.tag(conv, labels.TEAM)                                 # a label Jane still stays out of by default
    with pytest.raises(SendRefused):
        run(send_reply(w.db, WS, str(conv["_id"]), "auto", "k3", agent.AGENT_ACTOR, **args))
    assert run(send_reply(w.db, WS, str(conv["_id"]), "Your order is on its way", "k4", agent.AGENT_ACTOR, **args,
                          order_update=True))["delivery"] == "accepted"


def test_a_label_added_while_jane_is_writing_stops_the_reply(w):
    _, conv = w.message(GLORIA)
    plain = w.llm

    async def slow(system, user):
        if "You label" not in system:
            await w.db[CONVERSATIONS].update_one({"_id": conv["_id"]}, {"$set": {"tags": ["Personal"]}})
        return await plain(system, user)
    w.llm = slow
    out, _ = w.message(GLORIA, "again")
    assert out["status"] == "left_to_people" and len(w.sent) == 1


def test_brands_that_saved_their_own_tags_get_the_new_labels_once(w):
    run(w.db[labels.PREFS].insert_one({"workspace_id": WS, "tag_presets": ["Wholesale"]}))
    assert run(workdesk._prefs(w.db, WS))["tag_presets"] == [labels.CLIENTS, labels.PERSONAL, labels.TEAM, "Wholesale"]
    assert w.prefs(tag_presets=["Wholesale"])["tag_presets"] == ["Wholesale"]
    assert run(workdesk._prefs(w.db, WS))["tag_presets"] == ["Wholesale"]       # removed on purpose stays removed


# ── People known before they write ───────────────────────────────────────────

def test_a_number_added_beforehand_is_labelled_from_the_first_message(w):
    run(workdesk.add_people(people="Gloria 0803 123 4567\nNaomi: +234 803 000 1111", label="Personal", db=w.db, brand_ctx=CTX))
    out, conv = w.message(GLORIA)
    assert conv["tags"] == ["Personal"] and out["status"] == "left_to_people" and not w.sent
    run(workdesk.delete_person("08031234567", db=w.db, brand_ctx=CTX))
    out, conv = w.message(GLORIA, "price?")
    assert conv["tags"] == [] and out["status"] == "auto_sent"
    with pytest.raises(HTTPException):
        run(workdesk.add_people(people="Gloria", label="Personal", db=w.db, brand_ctx=CTX))


def test_new_people_only_skips_saved_contacts_but_answers_ads_and_strangers(w):
    w.prefs(jane_replies_to="new_people")
    assert w.from_phone("smb_app_state_sync", {"state_sync": [
        {"type": "contact", "action": "add", "contact": {"full_name": "Gloria A", "phone_number": GLORIA}}]}) == 1
    out, conv = w.message(GLORIA)
    assert out["code"] == "known" and not w.sent and not w.alerts
    assert w.message(STRANGER)[0]["status"] == "auto_sent"
    run(agent.hand_back(w.db, WS, str(conv["_id"]), "u1"))                       # the owner lets Jane in here
    assert w.message(GLORIA, "price?")[0]["status"] == "auto_sent"


def test_a_saved_contact_who_taps_an_ad_is_answered(w):
    w.prefs(jane_replies_to="new_people")
    run(labels.note_person(w.db, WS, GLORIA, saved=True))
    out, conv = w.message(GLORIA, "I saw your ad", ad="ad_1")
    assert out["status"] == "auto_sent" and conv["tags"] == [labels.AD_LEAD]


def test_ads_only(w):
    w.prefs(jane_replies_to="ads_only")
    assert w.message(STRANGER)[0]["code"] == "not_from_ad" and not w.sent
    assert w.message(GLORIA, "I saw your ad", ad="ad_1")[0]["status"] == "auto_sent"
    with pytest.raises(HTTPException):
        w.prefs(jane_replies_to="nobody")


def test_everyone_stays_the_default(w):
    run(labels.note_person(w.db, WS, GLORIA, saved=True))
    assert run(workdesk._prefs(w.db, WS))["jane_replies_to"] == "everyone"
    assert w.message(GLORIA)[0]["status"] == "auto_sent"


# ── The phone ────────────────────────────────────────────────────────────────

def _echo(to, text, mid="echo_1", ago=0):
    return {"message_echoes": [{"from": "2348000000001", "to": to, "id": mid, "type": "text", "text": {"body": text},
                                "timestamp": str(int((now() - timedelta(seconds=ago)).timestamp()))}]}


def test_replying_from_the_phone_makes_jane_step_back(w):
    _, conv = w.message(STRANGER, "Can I speak to someone")
    w.from_phone("smb_message_echoes", _echo(STRANGER, "Hi, it's me. Call you at 5"))
    w.from_phone("smb_message_echoes", _echo(STRANGER, "Hi, it's me. Call you at 5"))      # Meta sends it twice
    rows = run(w.db[MESSAGES].find({"actor_id": labels.PHONE_ACTOR}).to_list(5))
    assert len(rows) == 1 and rows[0]["direction"] == "outbound"
    out, _ = w.message(STRANGER, "ok great")
    assert out["status"] != "auto_sent" and len(w.sent) == 1


def test_the_phones_own_greeting_is_not_the_owner(w):
    _, conv = w.message(STRANGER, "Hello")
    w.from_phone("smb_message_echoes", _echo(STRANGER, "Thanks for contacting us!", ago=58))
    assert w.message(STRANGER, "how much?")[0]["status"] == "auto_sent"


def test_the_phones_greeting_is_not_the_owner_even_when_it_lands_late(w):
    """Meta's greeting can echo back ~16s after the customer writes — past the old 8s cutoff but far
    faster than a person. It must still count as automatic, or Jane wrongly steps back for the whole
    chat (seen in prod: Naomi's Prestige, 31 Dec 2026)."""
    _, conv = w.message(STRANGER, "Hello")                                   # inbound is timestamped 60s ago
    w.from_phone("smb_message_echoes", _echo(STRANGER, "Thanks for contacting us!", ago=44))   # 16s after it
    assert run(w.db[MESSAGES].find_one({"actor_id": labels.PHONE_ACTOR}))["automatic"] is True
    assert w.message(STRANGER, "how much?")[0]["status"] == "auto_sent"


def test_a_person_already_in_the_chat_is_not_mistaken_for_the_greeting(w):
    """A real owner reply (slow) marks the chat as a person's; a later quick line from them reads as
    the owner too, not the app's greeting — so the widened window never suppresses a live hand-off."""
    _, conv = w.message(STRANGER, "Hello")
    w.from_phone("smb_message_echoes", _echo(STRANGER, "Hello, this is Naomi", mid="p1", ago=8))   # 52s after: a person
    w.from_phone("smb_message_echoes", _echo(STRANGER, "one sec", mid="p2", ago=44))               # 16s, but a person is here
    flags = {r["provider_message_id"]: r["automatic"]
             for r in run(w.db[MESSAGES].find({"actor_id": labels.PHONE_ACTOR}).to_list(5))}
    assert flags == {"p1": False, "p2": False}
    assert w.message(STRANGER, "how much?")[0]["status"] != "auto_sent"       # Jane stays stepped back


def test_a_chat_the_owner_started_is_theirs(w):
    w.prefs(jane_replies_to="new_people")
    w.from_phone("smb_message_echoes", _echo(GLORIA, "Happy birthday!"))
    assert w.message(GLORIA, "thank you!!")[0]["code"] == "handled" and not w.sent


def test_past_chats_keep_who_and_never_what(w):
    w.from_phone("history", {"history": [{"threads": [
        {"id": GLORIA, "messages": [{"from": "2348000000001", "text": {"body": "secret"}}, {"from": GLORIA}]},
        {"id": STRANGER, "messages": [{"from": STRANGER, "text": {"body": "hello?"}}]}]}]})
    rows = run(w.db[labels.PEOPLE].find({}).to_list(5))
    assert [r["phone"] for r in rows] == [GLORIA] and "secret" not in str(rows)
    assert run(w.db[MESSAGES].count_documents({})) == 0 and run(w.db[RAW_EVENTS].count_documents({})) == 0


def test_a_removed_contact_is_new_again(w):
    for action in ("add", "remove"):
        w.from_phone("smb_app_state_sync", {"state_sync": [
            {"type": "contact", "action": action, "contact": {"phone_number": GLORIA}}]})
    w.prefs(jane_replies_to="new_people")
    assert w.message(GLORIA)[0]["status"] == "auto_sent"


@pytest.mark.parametrize("raw,want", [("0803 123 4567", GLORIA), ("+234 803-123-4567", GLORIA), ("00447700900123", "447700900123"),
                                      ("12", ""), ("", "")])
def test_numbers_are_read_the_way_people_write_them(raw, want):
    assert labels.phone(raw) == want


# ── Open, Sales, Completed ───────────────────────────────────────────────────

def test_moving_a_chat_is_saved_and_a_new_message_reopens_a_completed_one(w):
    _, conv = w.message(STRANGER)
    cid = str(conv["_id"])
    out = run(workdesk.update_desk(cid, body={"queue": "sales"}, db=w.db, brand_ctx=CTX))
    assert out["queue"] == "sales" and out["status"] == "open"
    run(workdesk.update_desk(cid, body={"status": "resolved"}, db=w.db, brand_ctx=CTX))
    _, conv = w.message(STRANGER, "one more thing")
    assert conv["status"] == "open" and conv["queue"] == ""
    with pytest.raises(HTTPException):
        run(workdesk.update_desk(cid, body={"queue": "elsewhere"}, db=w.db, brand_ctx=CTX))


def test_a_link_is_sent_as_an_address_people_can_tap():
    from app.agents.inbox.agent import plain_links
    assert plain_links("Start at [urisocial.com](https://www.urisocial.com/).") == "Start at https://www.urisocial.com/."
    assert plain_links("[See our plans](https://a.com/p) today") == "See our plans: https://a.com/p today"
    assert plain_links("Sizes [S, M] (ask us) https://a.com") == "Sizes [S, M] (ask us) https://a.com"


# ── Picking people instead of typing numbers ─────────────────────────────────

def test_people_to_pick_are_chats_and_phone_contacts_newest_first(w):
    w.message(STRANGER, "Hello")
    w.message(GLORIA, "Hi dear")
    w.from_phone("smb_app_state_sync", {"state_sync": [{"type": "contact", "action": "add",
        "contact": {"phone_number": "2348055555555", "full_name": "Mum"}}]})
    out = run(workdesk.people_to_pick(q="", limit=300, db=w.db, brand_ctx=CTX))
    phones = [p["phone"] for p in out["people"]]
    assert phones[:2] == [GLORIA, STRANGER] and "2348055555555" in phones and out["total"] == 3
    mum = next(p for p in out["people"] if p["phone"] == "2348055555555")
    assert mum["name"] == "Mum" and mum["in_phone"] and not mum["chatted_here"]
    assert [p["phone"] for p in run(workdesk.people_to_pick(q="mum", limit=300, db=w.db, brand_ctx=CTX))["people"]] \
        == ["2348055555555"]
    assert [p["phone"] for p in run(workdesk.people_to_pick(q="0803 123", limit=300, db=w.db, brand_ctx=CTX))["people"]] \
        == [GLORIA]


def test_picked_people_are_labelled_with_their_chats(w):
    _, conv = w.message(GLORIA, "Hi dear")
    res = run(workdesk.add_people(people="", label="Personal", picked=[{"phone": GLORIA, "name": "Gloria"},
                                  {"phone": "2348055555555"}, {"phone": "nope"}], db=w.db, brand_ctx=CTX))
    assert res["added"] == 2
    assert run(w.db[CONVERSATIONS].find_one({"_id": conv["_id"]}))["tags"] == ["Personal"]
    row = next(p for p in run(workdesk.people_to_pick(q="", limit=300, db=w.db, brand_ctx=CTX))["people"]
               if p["phone"] == GLORIA)
    assert row["label"] == "Personal"
    with pytest.raises(HTTPException):
        run(workdesk.add_people(people="", label="Personal", picked=[], db=w.db, brand_ctx=CTX))


def test_a_reply_from_the_phone_is_kept_on_what_the_team_has_and_resolving_settles_it(w):
    from app.agents.inbox import team_topics
    _, conv = w.message(STRANGER, "Can I speak to someone")
    assert team_topics.active(conv)
    w.from_phone("smb_message_echoes", _echo(STRANGER, "Hi, it's me. Call you at 5"))
    conv = run(w.db[CONVERSATIONS].find_one({"_id": conv["_id"]}))
    topic = team_topics.active(conv)[-1]
    assert topic["status"] == team_topics.TEAM_REPLIED and topic["team_said"][0]["text"] == "Hi, it's me. Call you at 5"
    run(workdesk.update_desk(str(conv["_id"]), body={"status": "resolved"}, db=w.db, brand_ctx=CTX))
    assert team_topics.active(run(w.db[CONVERSATIONS].find_one({"_id": conv["_id"]}))) == []
