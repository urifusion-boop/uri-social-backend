"""Passing a customer to a person: never silence, words a person would write, one useful alert.

From a real chat on 10 Dec 2026: a customer wrote "Yes" to buy the Pro Plan and got nothing back, and
the alert read "[The customer's photo shows: ...] — Needs a person: spam."."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId
from mongomock_motor import AsyncMongoMockClient

from app.agents.inbox import agent, handover, memory
from app.agents.inbox.entities import CONVERSATIONS, MESSAGES, OUTBOX, now
from app.services import brand_notifier

WS = "brnd_personal_u1"
CLS = {"intent": "purchase", "urgency": "normal", "sentiment": "neutral", "language": "en", "exclusions": [],
       "confidence": 95, "rationale": "", "emotion": "calm"}
NOTE = {"customer_line": "Lovely, I've passed your Pro Plan order to our team and they'll reply to you here.",
        "title": "Tolu wants to buy the Pro Plan", "summary": "Tolu agreed to the Pro Plan and is waiting to pay.",
        "next_step": "Send them the payment details.", "new": True}


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def _llm(cls=None, draft=None, note=None, notes=None, seen=None):
    async def llm(system, user):
        kind = ("label" if "You label" in system else "note" if "two short messages" in system
                else "memory" if "short notes" in system else "draft")
        if seen is not None:
            seen.setdefault(kind, []).append((system, user))
        return dict({"label": {**CLS, **(cls or {})}, "note": NOTE if note is None else note,
                     "memory": notes or {}, "draft": draft or {"reply": "", "action": "handoff", "confidence": 20}}[kind])
    return llm


@pytest.fixture
def world(monkeypatch):
    db = AsyncMongoMockClient()["handover"]
    alerts, sent = [], []

    async def notify(db_, user, ws, event, title, message, link=None, **k):
        alerts.append({"event": event, "title": title, "message": message, "link": link, **k})
        return {"email": {"sent": True}}

    async def transport(conv, account, text):
        sent.append(text)
        return f"out_{len(sent)}"
    async def in_app(db_, user, ws, event, title, message, link=None, metadata=None):
        bell.append({"event": event, "title": title})
    bell = []
    monkeypatch.setattr(brand_notifier, "notify", notify)
    monkeypatch.setattr(brand_notifier, "notify_in_app", in_app)
    conv_id = _run(db[CONVERSATIONS].insert_one({
        "workspace_id": WS, "kind": "dm", "platform": "whatsapp", "external_thread_id": "2348030000001",
        "display_name": "Tolu", "status": "open", "assignee_id": "", "channel_account_id": str(ObjectId()),
        "last_activity_at": now(), "reply_window_expires_at": now() + timedelta(hours=20)})).inserted_id
    _run(db[agent.SETTINGS].insert_one({"workspace_id": WS, "auto_reply_enabled": True, "business_hours": {
        "days": {d: True for d in agent._DAY_KEYS}, "open": "00:00", "close": "23:59"}}))

    class World:
        n = 0

        def says(self, text, ago=0, attachments=None, direction="inbound", actor="", **extra):
            World.n += 1
            return str(_run(db[MESSAGES].insert_one({
                "workspace_id": WS, "conversation_id": str(conv_id), "direction": direction, "text": text,
                "attachments": attachments or [], "provider_message_id": f"m{World.n}", "actor_id": actor,
                "received_at": now() - timedelta(seconds=ago), **extra})).inserted_id)

        def run(self, msg, llm):
            return _run(agent.process_inbound(db, WS, str(conv_id), msg, llm, transport))

        def conv(self):
            return _run(db[CONVERSATIONS].find_one({"_id": conv_id}))
    w = World()
    w.db, w.alerts, w.sent, w.id, w.bell = db, alerts, sent, conv_id, bell
    return w


# ── Never silent ─────────────────────────────────────────────────────────────

def test_a_yes_after_a_busy_hour_is_answered(world):
    for i in range(14):                     # the real chat: more than ten replies in the hour
        world.says(f"question {i}", ago=3000 - i * 120)
        world.says(f"answer {i}", ago=2970 - i * 120, direction="outbound", actor=agent.AGENT_ACTOR)
    out = world.run(world.says("Yes"), _llm(draft={"reply": "Great, your order is noted.", "action": "answer", "confidence": 96}))
    assert out["status"] == "auto_sent" and world.sent == ["Great, your order is noted."]


def test_two_bots_answering_each_other_still_stop(world):
    for i in range(12):
        world.says("Thank you for contacting us, an agent will be with you soon", ago=600 - i * 20)
        world.says("Hello!", ago=599 - i * 20, direction="outbound", actor=agent.AGENT_ACTOR)
    out = world.run(world.says("Thank you for contacting us, an agent will be with you soon"),
                    _llm(draft={"reply": "Hello!", "action": "answer", "confidence": 96}))
    assert world.sent == [] and "another bot" in out["reason"]


def test_after_a_hand_over_jane_keeps_helping_and_the_wait_stays_open(world):
    world.run(world.says("Yes"), _llm())
    assert world.sent == [NOTE["customer_line"]] and world.conv()["handover"]["summary"] == NOTE["summary"]
    seen = {}
    out = world.run(world.says("Hello"), _llm({"intent": "engagement"}, {
        "reply": "Hello! Anything else I can help with?", "action": "answer", "confidence": 95}, seen=seen))
    assert out["status"] == "auto_sent" and len(world.sent) == 2
    assert NOTE["summary"] in seen["draft"][0][1] and "with_the_team" in seen["draft"][0][0]
    conv = world.conv()
    assert conv["needs_human"] is True and conv["handover"]          # "hello" didn't settle the order
    assert len(world.alerts) == 1


def test_a_person_replying_ends_the_hand_over(world):
    world.run(world.says("Yes"), _llm())
    _run(agent.record_outcome(world.db, WS, str(world.id), "", "Here are the details"))
    assert not handover.open_handover(world.conv()) and world.conv()["needs_human"] is False


# ── What the business reads ──────────────────────────────────────────────────

def test_the_alert_reads_like_a_person_wrote_it(world):
    photo = [{"type": "image", "description": "a bank transfer receipt for N75,000", "key": "k"}]
    world.run(world.says("[Photo] I have paid", attachments=photo), _llm())
    a = world.alerts[0]
    assert a["title"] == "Tolu wants to buy the Pro Plan"
    assert a["message"] == (
        "Tolu agreed to the Pro Plan and is waiting to pay.\n\n"
        'They wrote: "I have paid"\nAttachment 1: photo\n\n'
        f'Jane told them: "{NOTE["customer_line"]}"\n\n'
        "What to do: Send them the payment details.")
    assert "photo shows" not in a["message"] and a["link"].endswith(f"&conversation={world.id}")


def test_the_alert_is_still_readable_when_no_words_could_be_written(world):
    world.run(world.says("Can I speak to a real person please"), _llm(note={}))
    a = world.alerts[0]
    assert a["title"] == "Tolu is waiting for your reply" and "They asked to speak to a person." in a["message"]
    assert world.sent == [agent.HOLDING_REPLIES["human"]]


def test_junk_gets_no_reply_and_no_alert(world):
    out = world.run(world.says("Win big!! click http://x.test"), _llm({"intent": "spam", "confidence": 97}))
    assert out["status"] == "spam" and not world.sent and not world.alerts
    assert not world.conv().get("needs_human")


def test_a_guess_at_junk_is_treated_as_a_customer():
    assert agent.coerce_classification({"intent": "spam", "confidence": 60}, "see this")["intent"] == "other"


def test_the_team_hears_again_only_when_there_is_something_new_or_nobody_came():
    t = now()
    told = {"alerted_at": t - timedelta(minutes=10)}
    assert handover.should_alert(None, False, False, t)
    assert handover.should_alert(told, True, False, t) and not handover.should_alert(told, False, False, t)
    assert not handover.should_alert(told, True, True, t)               # a person is already in the chat
    assert handover.should_alert({"alerted_at": t - timedelta(hours=2)}, False, True, t)


def test_a_customer_without_a_name_is_named_by_number_or_channel():
    assert handover.who({"platform": "whatsapp", "external_thread_id": "2348030000001"}) == "+2348030000001"
    assert handover.who({"platform": "instagram", "external_thread_id": "178"}) == "A customer on Instagram"


# ── What the customer may be told ────────────────────────────────────────────

@pytest.mark.parametrize("line", [
    "Your refund has been approved, the team will reply here.", "The team will reply within 2 hours.",
    "It costs ₦5,000 and the team will reply here.", "See https://x.test for help.", "We'll get back to you today.",
    "Call us on 0803 123 4567.", "You'll get a discount from the team.", ""])
def test_a_holding_line_never_promises_or_states_facts(line):
    assert handover.safe_line(line, "I want it today") == ""


def test_a_holding_line_may_name_what_they_asked_about():
    line = "I'm sorry about that. I've passed your refund request to our team and they'll reply to you here."
    assert handover.safe_line(line, "I want a refund for my order") == line


# ── Memory ───────────────────────────────────────────────────────────────────

def test_old_topics_are_noted_and_given_to_jane(world):
    for i in range(30):
        world.says("I want the orange wrap dress in size 12" if i == 0 else f"chat {i}", ago=9000 - i * 60,
                   direction="outbound" if i % 2 else "inbound", actor=agent.AGENT_ACTOR if i % 2 else "")
    seen = {}
    notes = {"topics": [{"topic": "Wrap dress", "status": "open", "details": "Wants orange, size 12."}], "customer": ""}
    world.run(world.says("back to the first one we discussed"), _llm(
        draft={"reply": "Sure, the orange one in 12.", "action": "answer", "confidence": 95}, notes=notes, seen=seen))
    assert "size 12" in seen["memory"][0][1] and "Wants orange, size 12." in seen["draft"][0][1]
    assert world.conv()["memory"]["topics"][0]["topic"] == "Wrap dress"
    seen.clear()                            # nothing new has dropped out of view: no second call
    world.run(world.says("thanks"), _llm(draft={"reply": "Welcome!", "action": "answer", "confidence": 95}, seen=seen))
    assert "memory" not in seen and "Wants orange" in seen["draft"][0][1]


def test_a_short_chat_needs_no_notes(world):
    seen = {}
    world.run(world.says("hi"), _llm({"intent": "engagement"}, {"reply": "Hi!", "action": "answer", "confidence": 95}, seen=seen))
    assert "memory" not in seen and "notes_on_earlier_chat" not in seen["draft"][0][0]


def test_the_newest_message_is_read_in_a_chat_of_hundreds(world):
    for i in range(230):
        world.says(f"old {i}", ago=90000 - i * 100, direction="outbound" if i % 2 else "inbound",
                   actor=agent.AGENT_ACTOR if i % 2 else "")
    out = world.run(world.says("Are you open now?"), _llm(draft={"reply": "Yes, we are.", "action": "answer", "confidence": 95}))
    assert out["status"] == "auto_sent" and world.sent == ["Yes, we are."]


def test_notes_keep_open_topics_over_settled_ones():
    many = [{"topic": f"t{i}", "status": "open" if i < 8 else "settled", "details": "d"} for i in range(13)]
    kept = memory.clean({"topics": many})["topics"]
    assert len(kept) == memory.MAX_TOPICS and sum(t["status"] == "open" for t in kept) == 8


# ── Pidgin ───────────────────────────────────────────────────────────────────

def test_the_reply_language_is_the_request_then_the_remembered_choice_then_their_own_language():
    rl = agent.reply_language
    assert rl({"language": "en", "language_request": "pcm"}) == "pcm"            # "can we talk in pidgin?"
    assert rl({"language": "en", "language_request": ""}, "pcm") == "pcm"        # asked earlier, still holds
    assert rl({"language": "pcm", "language_request": "en"}, "pcm") == "en"      # "speak in normal English", any wording
    assert rl({"language": "en", "language_request": "default"}, "pcm") == "en"  # "no more pidgin"
    assert rl({"language": "pcm", "language_request": ""}) == "pcm"             # no request: the language they write in
    assert rl({"language": "yo", "language_request": ""}) == "yo"
    assert rl({"language": "other", "language_request": ""}) == "en"


def test_language_codes_from_the_model_are_cleaned():
    assert agent._language("PCM") == "pcm" and agent._language("en-NG") == "en-ng"
    assert agent._language("Nigerian Pidgin") == "other" and agent._language(None) == "other"
    assert agent._language_request(None) == "" and agent._language_request("null") == ""
    assert agent._language_request("EN") == "en" and agent._language_request("default") == "default"
    assert agent._language_request("plain english please") == ""


def _drafted_in(seen):
    """The language rule each draft was written under, read from the drafting prompt."""
    from app.agents.inbox.voice import MIRROR_PIDGIN_RULE
    return [MIRROR_PIDGIN_RULE in system + user for system, user in seen.get("draft", [])]


def test_a_language_the_customer_asks_for_is_kept_on_the_conversation_until_they_ask_again(world):
    seen: dict = {}
    reply = {"reply": "Sure.", "action": "answer", "confidence": 95}
    world.run(world.says("Can we talk in pidgin?"), _llm(cls={"language": "en", "language_request": "pcm"}, draft=reply, seen=seen))
    assert world.conv()["reply_language"] == "pcm"
    # Later messages in English, with no request, are still answered in Pidgin.
    world.run(world.says("What is URI?"), _llm(cls={"language": "en", "language_request": None}, draft=reply, seen=seen))
    assert world.conv()["reply_language"] == "pcm"
    # Any wording the model reads as a request for English switches it back, and it stays.
    world.run(world.says("Speak in normal English"), _llm(cls={"language": "en", "language_request": "en"}, draft=reply, seen=seen))
    world.run(world.says("Hello"), _llm(cls={"language": "en", "language_request": None}, draft=reply, seen=seen))
    assert world.conv()["reply_language"] == "en"
    assert _drafted_in(seen) == [True, True, False, False]


def test_the_label_step_is_asked_for_a_language_request_in_any_wording():
    assert "language_request" in agent._CLASSIFY_SYSTEM and "any wording" in agent._CLASSIFY_SYSTEM


# ── Orders and restarts ──────────────────────────────────────────────────────

def test_a_confirmed_order_is_answered_and_the_team_is_told_to_send_payment(world, monkeypatch):
    from app.agents.inbox import order_flow

    async def step(*a, **k):
        return [order_flow._source("ORDER 1 CONFIRMED", event="order_confirmed")]
    monkeypatch.setattr(order_flow, "step", step)
    monkeypatch.setattr("app.core.primary_db.primary", lambda db: db)
    world.run(world.says("Yes"), _llm(draft={"reply": "Your order is confirmed. The team will send the payment details here.",
                                             "action": "answer", "confidence": 97, "cited": ["S1"]}))
    assert world.sent == ["Your order is confirmed. The team will send the payment details here."]
    assert len(world.alerts) == 1 and "What to do: Send them the payment details." in world.alerts[0]["message"]
    assert world.conv()["needs_human"] is True


def test_a_message_cut_off_by_a_restart_is_picked_up_once(world):
    world.says("Yes", ago=600)
    _run(world.db[CONVERSATIONS].update_one({"_id": world.id}, {"$set": {"last_activity_at": now() - timedelta(minutes=10)}}))
    llm = _llm(draft={"reply": "Great!", "action": "answer", "confidence": 96})

    async def transport(conv, account, text):
        world.sent.append(text)
        return "out_x"
    assert _run(agent.pick_up_missed(world.db, transport=transport, llm=llm)) == 1
    assert world.sent == ["Great!"]
    assert _run(agent.pick_up_missed(world.db, transport=transport, llm=llm)) == 0


def test_a_chat_past_its_limit_tells_both_sides_once(world, monkeypatch):
    from app.agents.inbox import onebox

    async def blocked(*a, **k):
        return onebox.Decision(False, "message_cap", "This conversation reached its 150-message limit, so the AI stopped replying")
    monkeypatch.setattr(onebox, "ENFORCE", True)
    monkeypatch.setattr(onebox, "authorize", blocked)
    for text in ("hello", "are you there?"):
        world.run(world.says(text), _llm())
    assert world.sent == [agent.HOLDING_REPLIES["human"]] and len(world.alerts) == 1


def test_messages_sent_in_the_same_second_keep_their_order():
    ids, at = [ObjectId() for _ in range(3)], now()
    rows = [{"_id": i, "received_at": at} for i in (ids[2], ids[0], ids[1])]
    assert [r["_id"] for r in agent.oldest_first(rows)] == ids


# ── Found by talking to Jane on staging, 11 Dec ──────────────────────────────

@pytest.mark.parametrize("text", ["ok what about refunds if I don't like it?", "what is your refund policy?",
                                  "do you give refunds?", "can I get a refund if it doesn't work?"])
def test_asking_about_refunds_is_a_question(text):
    assert agent.keyword_exclusions(text) == []


@pytest.mark.parametrize("text", ["I want my money back now", "refund me", "what about my refund", "please refund my payment",
                                  "I paid yesterday, do you do refunds?", "if I don't get my money back I will report",
                                  "where is the refund you promised"])
def test_asking_for_the_money_back_still_reaches_a_person(text):
    assert "refund" in agent.keyword_exclusions(text)


def _old(world, minutes=10, **extra):
    world.says("Yes", ago=minutes * 60, **extra)
    _run(world.db[CONVERSATIONS].update_one({"_id": world.id}, {"$set": {"last_activity_at": now() - timedelta(minutes=minutes)}}))


def _later(world, minutes):
    """Move the chat's clock on: the customer's message is `minutes` old, and the chat's last activity
    is old enough for the next pick-up run."""
    _run(world.db[MESSAGES].update_many({"direction": "inbound"}, {"$set": {"received_at": now() - timedelta(minutes=minutes)}}))
    _run(world.db[CONVERSATIONS].update_one({"_id": world.id}, {"$set": {"last_activity_at": now() - timedelta(minutes=5)}}))


def test_while_the_ai_is_down_jane_asks_the_customer_to_wait_and_answers_once_it_is_back(world):
    """15 Dec: the OpenAI account ran out of credit for 25 minutes and "I want to subscribe" got
    "I've asked a member of our team to pick this up". Now the customer is asked to wait, once,
    and Jane answers herself when the AI is back. Nobody on the team is pulled in."""
    async def down(system, user):
        raise RuntimeError("Error code: 429 - You have no credits remaining.")

    async def transport(conv, account, text):
        world.sent.append(text)
        return f"out_{len(world.sent)}"
    _old(world)
    mid = str(_run(world.db[MESSAGES].find_one({"direction": "inbound"}))["_id"])
    with pytest.raises(RuntimeError):
        world.run(mid, down)
    assert _run(world.db[MESSAGES].find_one({"direction": "inbound"}))["reply_state"] == "failed" and not world.sent
    _run(agent.pick_up_missed(world.db, transport=transport, llm=down))
    assert world.sent == [agent.WAIT_LINE] and not world.alerts
    _later(world, 14)
    _run(agent.pick_up_missed(world.db, transport=transport, llm=down))
    assert world.sent == [agent.WAIT_LINE] and not world.alerts          # said once, still trying
    assert not world.conv().get("needs_human")
    _later(world, 18)
    llm = _llm(draft={"reply": "Uri Social helps you sell more. Sign up here.", "action": "answer", "confidence": 96})
    assert _run(agent.pick_up_missed(world.db, transport=transport, llm=llm)) == 1
    assert world.sent == [agent.WAIT_LINE, "Uri Social helps you sell more. Sign up here."]
    assert not world.alerts and not world.conv().get("needs_human")


def test_a_message_the_ai_still_fails_on_after_half_an_hour_reaches_a_person(world):
    async def down(system, user):
        raise RuntimeError("model is down")

    async def transport(conv, account, text):
        world.sent.append(text)
        return f"out_{len(world.sent)}"
    _old(world)
    _run(agent.pick_up_missed(world.db, transport=transport, llm=down))
    _later(world, 35)
    _run(agent.pick_up_missed(world.db, transport=transport, llm=down))
    # One line to the customer in all, and the team is told what they were told.
    assert world.sent == [agent.WAIT_LINE]
    assert len(world.alerts) == 1 and "technical problem" in world.alerts[0]["message"]
    assert world.conv()["needs_human"] is True


def test_no_wait_line_when_a_person_is_already_on_the_chat(world):
    async def down(system, user):
        raise RuntimeError("model is down")

    async def transport(conv, account, text):
        world.sent.append(text)
        return "out_w"
    _old(world)
    _run(world.db[CONVERSATIONS].update_one({"_id": world.id}, {"$set": {"assignee_id": "teammate"}}))
    _run(agent.pick_up_missed(world.db, transport=transport, llm=down))
    assert world.sent == []


def test_a_reply_cut_off_between_reading_and_sending_is_picked_up(world):
    _old(world, reply_state="working")
    mid = str(_run(world.db[MESSAGES].find_one({}))["_id"])
    _run(world.db[agent.CLASSIFICATIONS].insert_one({"workspace_id": WS, "message_id": mid}))

    async def transport(conv, account, text):
        return "out_z"
    llm = _llm(draft={"reply": "Great!", "action": "answer", "confidence": 96})
    assert _run(agent.pick_up_missed(world.db, transport=transport, llm=llm)) == 1
    assert _run(world.db[MESSAGES].find_one({"_id": ObjectId(mid)}))["reply_state"] == "done"


def test_messages_answered_before_this_release_are_left_alone(world):
    _old(world)
    mid = str(_run(world.db[MESSAGES].find_one({}))["_id"])
    _run(world.db[agent.CLASSIFICATIONS].insert_one({"workspace_id": WS, "message_id": mid}))
    assert _run(agent.pick_up_missed(world.db, llm=_llm())) == 0


def test_a_reply_that_could_not_be_delivered_tells_the_owner(world):
    async def refuses(conv, account, text):
        raise RuntimeError("token expired")
    _run(agent.process_inbound(world.db, WS, str(world.id), world.says("price?"),
                               _llm(draft={"reply": "It is N5.", "action": "answer", "confidence": 96}), refuses))
    assert len(world.alerts) == 1 and "couldn't be delivered" in world.alerts[0]["message"]
    assert "Jane told them" not in world.alerts[0]["message"]


def test_money_back_may_be_called_a_refund():
    line = "I'm sorry about this. Your refund request is with our team and they'll reply to you here."
    assert handover.safe_line(line, "I want my money back now") == line


# ── Open or closed now (what Onebox shows) ───────────────────────────────────

def _hours(**extra):
    return {**agent.DEFAULT_SETTINGS["business_hours"], **extra}


def test_after_closing_onebox_shows_closed_until_tomorrow_morning():
    at = datetime(2026, 12, 15, 17, 47, tzinfo=timezone.utc)        # Tue 6:47 PM in Lagos
    assert agent.hours_now(_hours(), at) == {"open": False, "timezone": "Africa/Lagos", "now": "18:47",
                                              "changes_at": "09:00", "changes_day": "tomorrow"}


def test_during_hours_onebox_shows_when_it_closes_today():
    at = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)         # Tue 11:00 AM in Lagos
    assert agent.hours_now(_hours(), at)["open"] is True
    assert (agent.hours_now(_hours(), at)["changes_at"], agent.hours_now(_hours(), at)["changes_day"]) == ("18:00", "today")


def test_a_day_off_skips_to_the_next_open_day():
    at = datetime(2026, 12, 19, 18, 0, tzinfo=timezone.utc)         # Sat 7 PM; Sunday is off
    h = agent.hours_now(_hours(), at)
    assert h["open"] is False and (h["changes_at"], h["changes_day"]) == ("09:00", "Mon")


def test_hours_past_midnight_close_the_next_day():
    at = datetime(2026, 12, 15, 22, 0, tzinfo=timezone.utc)         # Tue 11 PM, open 20:00 to 02:00
    h = agent.hours_now(_hours(open="20:00", close="02:00"), at)
    assert h["open"] is True and (h["changes_at"], h["changes_day"]) == ("02:00", "tomorrow")


# ── Email only for an escalation (17 Dec 2026: owners were emailed for every message) ──

def test_a_draft_jane_wasnt_sure_of_goes_to_the_bell_not_email(world):
    world.run(world.says("Do you deliver to Ibadan?"), _llm({"intent": "question"}, {
        "reply": "Yes we do.", "action": "answer", "confidence": 30}))
    assert world.alerts == [] and len(world.bell) == 1 and world.conv()["needs_human"] is True


def test_a_complaint_is_emailed_once_and_what_follows_goes_to_the_bell(world, monkeypatch):
    monkeypatch.setattr(handover, "NEW_DETAIL_AFTER", timedelta(0))
    angry = {"intent": "complaint", "sentiment": "negative"}
    world.run(world.says("My order never arrived"), _llm(angry))
    world.run(world.says("Still nothing, this is the third time"), _llm(angry))
    assert len(world.alerts) == 1 and world.alerts[0]["event"] == "inbox_needs_reply"
    assert len(world.bell) == 1 and world.conv()["handover"]["emailed_at"]


def test_asking_for_a_person_is_an_escalation():
    assert agent.is_escalation({"wants_human": True}, "", "Below the 70% confidence threshold")
    assert agent.is_escalation({"intent": "question"}, "refund", "")
    assert agent.is_escalation({}, "", "Marked urgent")
    assert agent.is_escalation({}, "", "Send pricing questions to Ada", voice_handoff="Send pricing questions to Ada")
    for reason in ("Below the 70% confidence threshold", "No approved FAQ answers what they asked",
                   "Outside business hours", "Draft used words your Brand Playbook or Brand Voice says to avoid",
                   "Pidgin replies wait for a person to check (your Brand Voice setting)"):
        assert not agent.is_escalation({"intent": "question"}, "", reason), reason


def test_a_labelled_chat_goes_to_the_bell_not_email(world):
    from app.agents.inbox import labels
    _run(world.db[CONVERSATIONS].update_one({"_id": world.id}, {"$set": {"tags": ["VIP"]}}))
    async def quiet(db, ws, conv):
        return {"code": "label", "label": "VIP", "text": "Labelled VIP"}
    import pytest as _p
    mp = _p.MonkeyPatch(); mp.setattr(labels, "quiet", quiet)
    try:
        world.run(world.says("Hi, it's me again"), _llm())
    finally:
        mp.undo()
    assert world.alerts == [] and len(world.bell) == 1


def test_messages_processed_side_by_side_send_one_email(world):
    conv = world.conv()
    note = {**NOTE, "new": True}
    target = {"text": "hi", "attachments": []}
    settings = {"alert_emails": []}
    async def both():
        await asyncio.gather(*[agent._tell_team(world.db, WS, conv, target, note, "Marked urgent", "", settings)
                               for _ in range(5)])
    _run(both())
    assert len(world.alerts) == 1


def test_a_customer_ready_to_pay_with_no_payment_details_reaches_a_person_at_once(world):
    out = world.run(world.says("Send the account number"), _llm(draft={
        "reply": "Sure, our account details are coming.", "action": "answer", "confidence": 95}))
    assert out["status"] in ("held", "drafted") and agent.PAY_WITHOUT_DETAILS in out["reason"]
    assert len(world.alerts) == 1                       # an escalation: emailed


def test_a_saved_bank_account_is_never_sent_to_a_customer(world):
    """Every payment goes through Squad. Bank details a shop saved before stay out of Jane's sources, so a draft that
    writes them anyway is caught instead of sent."""
    from app.agents.inbox import business
    _run(business.save(world.db, WS, {"payments": {"bank_name": "GTBank", "account_number": "0123456789"}}))
    out = world.run(world.says("Send the account number"), _llm(draft={
        "reply": "Pay to GTBank, 0123456789.", "action": "answer", "confidence": 95, "cited": ["S1"]}))
    assert out["status"] != "auto_sent" and not any("0123456789" in m for m in world.sent)


# ── No email storm in a live chat (24 Dec 2026: 8 emails in 17 minutes while the owner was replying) ──

ANGRY = {"intent": "complaint", "sentiment": "negative"}


def test_no_email_while_a_person_is_answering_in_the_chat(world):
    world.run(world.says("My order never arrived"), _llm(ANGRY))
    assert len(world.alerts) == 1
    world.says("So sorry, checking now", direction="outbound", actor="u1", ago=60)
    _run(agent.record_outcome(world.db, WS, str(world.id), "u1", "So sorry, checking now"))
    world.run(world.says("This is the third time"), _llm(ANGRY))
    assert len(world.alerts) == 1


def test_a_reply_typed_on_the_business_phone_also_counts(world):
    world.says("Omo chai sorry", direction="outbound", actor=None, ago=120)
    world.run(world.says("My order never arrived"), _llm(ANGRY))
    assert world.alerts == [] and len(world.bell) == 1


def _emailed(world, hours_ago):
    _run(world.db["notifications"].insert_one({
        "user_id": "u1", "metadata": {"event": "inbox_needs_reply", "dedupe_key": str(world.id)},
        "created_at": datetime.utcnow() - timedelta(hours=hours_ago)}))


def test_one_email_per_chat_every_two_hours(world):
    _emailed(world, 1)
    world.run(world.says("My order never arrived"), _llm(ANGRY))
    assert world.alerts == [] and len(world.bell) == 1


def test_a_chat_emailed_long_ago_is_emailed_again(world):
    _emailed(world, 3)
    world.says("Hi, how can I help?", direction="outbound", actor="u1", ago=3600)
    world.run(world.says("My order never arrived"), _llm(ANGRY))
    assert len(world.alerts) == 1
