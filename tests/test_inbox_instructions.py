"""Conversation rules: instructions Jane follows while she writes a reply, the goal switch, the
ad a chat started from, and the "try it" preview."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from bson import ObjectId

from app.agents.inbox import agent, instructions
from app.agents.inbox.entities import CONVERSATIONS, MESSAGES
from app.agents.inbox.ingest import _upsert_conversation, ad_text, parse_meta_event

mongomock_motor = pytest.importorskip("mongomock_motor")

WS = "ws"
PRICING = "When someone says we're expensive, explain the value they get and invite them to book a demo."


def run(coro):
    return asyncio.run(coro)


def db():
    return mongomock_motor.AsyncMongoMockClient()["t"]


CLS = {"intent": "product_question", "urgency": "normal", "sentiment": "neutral", "language": "en",
       "exclusions": [], "confidence": 95, "rationale": "asks"}


class Llm:
    """Labels on the label prompt; on the reply prompt, cites the first source whose text contains `cite`."""

    def __init__(self, cite="rule:", reply="It pays for itself in a month. Want to book a demo?"):
        self.cite, self.reply, self.reply_prompts = cite, reply, []

    async def __call__(self, system, user):
        if "You label" in system:
            return dict(CLS)
        self.reply_prompts.append((system, json.loads(user)))
        ids = [s["id"] for s in json.loads(user)["SOURCES"] if self.cite and self.cite in s["text"]]
        return {"reply": self.reply, "action": "answer", "cited": ids[:1], "confidence": 95, "unanswered": []}


async def seed_conv(d, text="Why does it cost so much?", **conv):
    every_day = {k: True for k in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")}
    await d[agent.SETTINGS].insert_one({"workspace_id": WS, "auto_reply_enabled": True, "goal": "Book a demo.",
                                        "business_hours": {"days": every_day, "open": "00:00", "close": "23:59"}})
    cid = (await d[CONVERSATIONS].insert_one({
        "workspace_id": WS, "kind": "dm", "platform": "whatsapp", "status": "open", "assignee_id": "",
        "external_thread_id": "U1", "channel_account_id": "A1",
        "reply_window_expires_at": datetime.now(timezone.utc) + timedelta(hours=20), **conv})).inserted_id
    await d[MESSAGES].insert_one({"workspace_id": WS, "conversation_id": str(cid), "direction": "inbound",
                                  "text": text, "provider_message_id": "m1",
                                  "received_at": datetime.now(timezone.utc)})
    return str(cid)


def suggest(d, cid, llm):
    with patch("app.agents.inbox.site_knowledge.ensure_fresh", return_value=None), \
         patch("app.agents.inbox.site_knowledge.relevant", return_value=[]):
        return run(agent.suggest(d, WS, cid, llm))


# ── Storing rules ────────────────────────────────────────────────────────────

def test_a_rule_is_plain_text_tidied_and_on_by_default():
    assert instructions.normalize({"text": "  When  someone asks\nabout delivery, share the fee. "}) == {
        "text": "When someone asks about delivery, share the fee.", "enabled": True}
    assert instructions.normalize({"text": "x", "enabled": False})["enabled"] is False


@pytest.mark.parametrize("text", ["", "   ", "x" * (instructions.MAX_LEN + 1)])
def test_an_empty_or_too_long_rule_is_refused_with_a_reason(text):
    with pytest.raises(instructions.InstructionError):
        instructions.normalize({"text": text})


def test_create_edit_switch_off_and_delete():
    d = db()
    made = run(instructions.create(d, WS, {"text": PRICING}, "u1"))
    assert made["enabled"] and made["followed_count"] == 0
    off = run(instructions.update(d, WS, made["id"], {"enabled": False}, "u1"))
    assert off["text"] == PRICING and off["enabled"] is False          # switching off keeps the words
    edited = run(instructions.update(d, WS, made["id"], {"text": "When asked about price, invite a demo."}, "u1"))
    assert edited["text"].startswith("When asked") and edited["enabled"] is False
    assert run(instructions.update(d, "other", made["id"], {"text": "hijack"}, "u2")) is None
    assert run(instructions.delete(d, "other", made["id"])) is False   # another workspace can't delete it
    assert run(instructions.delete(d, WS, made["id"])) is True
    assert run(instructions.list_instructions(d, WS)) == []


def test_times_always_carry_their_utc_offset():
    naive = datetime(2026, 12, 9, 12, 0)                      # as Mongo returns it
    out = instructions.public({"instruction_id": "a", "text": "t", "created_at": naive, "updated_at": naive})
    assert out["created_at"].endswith("+00:00") and out["last_followed_at"] is None


def test_a_workspace_can_have_at_most_thirty_rules():
    d = db()
    for i in range(instructions.MAX_INSTRUCTIONS):
        run(instructions.create(d, WS, {"text": f"Rule {i}"}, "u1"))
    with pytest.raises(instructions.InstructionError):
        run(instructions.create(d, WS, {"text": "one too many"}, "u1"))
    run(instructions.create(d, "other", {"text": "a different business"}, "u1"))


def test_only_enabled_rules_are_sources_and_they_count_as_approved():
    rows = [{"instruction_id": "a", "text": PRICING, "enabled": True},
            {"instruction_id": "b", "text": "Off rule", "enabled": False}]
    src = instructions.as_sources(rows)
    assert [s["id"] for s in src] == ["rule:a"]
    assert src[0]["approved"] is True and src[0]["text"].startswith("rule: ") and PRICING in src[0]["text"]


# ── The prompt ───────────────────────────────────────────────────────────────

def test_without_rules_the_prompt_is_exactly_what_it_was():
    assert agent.instructions_note([{"id": "faq:1", "text": "Q A"}]) == ""


def test_with_rules_jane_is_told_to_follow_them_by_meaning_below_the_safety_rules():
    note = agent.instructions_note(instructions.as_sources([{"instruction_id": "a", "text": PRICING}]))
    assert "by MEANING" in note and "can I get a discount?" in note
    assert "never overrides rules 1, 3, 6 and 7" in note and "hand-off cases" in note


def test_a_rule_reaches_the_reply_prompt_is_cited_and_counted():
    d = db()
    rule = run(instructions.create(d, WS, {"text": PRICING}, "u1"))
    run(instructions.create(d, WS, {"text": "Switched-off rule", "enabled": False}, "u1"))
    cid = run(seed_conv(d))
    llm = Llm()
    out = suggest(d, cid, llm)
    system, payload = llm.reply_prompts[0]
    assert "rule: sources" in system
    texts = [s["text"] for s in payload["SOURCES"]]
    assert any(PRICING in t for t in texts) and not any("Switched-off" in t for t in texts)
    assert out["draft"]["sources"][0]["id"] == f"rule:{rule['id']}"
    assert instructions.followed(out["draft"]) == [rule["id"]]
    stored = run(instructions.list_instructions(d, WS))
    assert next(r for r in stored if r["instruction_id"] == rule["id"])["followed_count"] == 1


def test_rules_jane_says_she_followed_count_as_cited_and_garbled_ids_are_ignored():
    src = instructions.as_sources([{"instruction_id": "a", "text": PRICING}]) + [
        {"id": "faq:1", "label": "FAQ", "text": "Q: price A: N30,000", "approved": True, "price_or_stock": False}]

    async def llm(system, user):
        assert "rules_followed" in system
        return {"rules_followed": ["S1", "S9"], "reply": "N30,000. Book a demo?", "action": "answer",
                "cited": ["S2"], "confidence": 90, "unanswered": []}
    d = run(agent.draft_reply("too expensive", [], src, "dm", "whatsapp", "Uri", llm))
    assert [s["id"] for s in d["sources"]] == ["faq:1", "rule:a"] and d["confidence"] == 90


def test_cheaper_and_affordable_are_price_questions():
    from app.agents.inbox.site_knowledge import asks_price
    assert asks_price("Is there a cheaper option?") and asks_price("anything affordable?")


def test_a_reply_built_on_a_rule_alone_can_go_out_on_its_own():
    """The owner wrote the rule, so its facts are approved like an FAQ's."""
    draft = {"text": "Delivery is N2,000 in Lagos.", "action": "answer",
             "sources": [{"id": "rule:a", "label": "Conversation rule", "approved": True}],
             "confidence": 95, "unanswered": False, "unverified": [], "cites_price_or_stock": False,
             "foreign_contacts": []}
    every_day = {k: True for k in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")}
    settings = agent.normalize_settings({"auto_reply_enabled": True, "business_hours": {
        "days": every_day, "open": "00:00", "close": "23:59"}})
    cls = agent.coerce_classification({**CLS, "exclusions": ["stock_or_price"]}, "how much is delivery?")
    conv = {"kind": "dm", "reply_window_expires_at": datetime.now(timezone.utc) + timedelta(hours=10)}
    assert agent.decide_auto_reply(settings, conv, cls, draft, 0, False) == (True, "")


def test_a_rule_that_states_a_price_hides_the_stale_playbook_range():
    sources = [{"id": "rule:a", "text": "rule: When asked about delivery, say it is ₦2,000 in Lagos."},
               {"id": "playbook:price_range", "text": "N15,000 - N100,000"}]
    assert [s["id"] for s in agent.prune_price_range(sources, "how much is it?")] == ["rule:a"]


# ── The goal switch ──────────────────────────────────────────────────────────

def test_the_goal_is_on_by_default_and_can_be_switched_off_without_losing_its_words():
    assert agent.normalize_settings({})["goal_enabled"] is True
    d = db()
    run(agent.save_settings(d, WS, {"goal": "Book a demo.", "goal_enabled": False}, "u1"))
    saved = run(agent.save_settings(d, WS, {"goal": "Book a demo."}, "u1"))   # a screen without the switch
    assert saved["goal_enabled"] is False and saved["goal"] == "Book a demo."


def test_a_switched_off_goal_is_left_out_of_the_reply_prompt():
    d = db()
    cid = run(seed_conv(d))
    llm = Llm(cite="")
    suggest(d, cid, llm)
    assert "business's goal is: Book a demo." in llm.reply_prompts[0][0]
    run(d[agent.SETTINGS].update_one({"workspace_id": WS}, {"$set": {"goal_enabled": False}}))
    suggest(d, cid, llm)
    assert "Book a demo." not in llm.reply_prompts[1][0]


# ── The ad a chat started from ───────────────────────────────────────────────

def test_the_ads_words_are_kept_from_a_messenger_referral():
    payload = {"object": "page", "entry": [{"id": "PAGE", "messaging": [{
        "sender": {"id": "U1"}, "timestamp": 1765000000000,
        "message": {"mid": "m1", "text": "Is this still available?",
                    "referral": {"source": "ADS", "ad_id": "AD1",
                                 "ads_context_data": {"ad_title": "Date Biscuits:  20% off this week"}}}}]}]}
    ev = parse_meta_event(payload)[0]
    assert ev["source_ad_id"] == "AD1" and ev["source_ad_text"] == "Date Biscuits: 20% off this week"


def test_the_ads_headline_and_body_are_kept_from_a_click_to_whatsapp_referral():
    payload = {"object": "whatsapp_business_account", "entry": [{"id": "WABA1", "changes": [{
        "field": "messages", "value": {
            "messaging_product": "whatsapp", "metadata": {"phone_number_id": "PN1"}, "contacts": [],
            "messages": [{"from": "234800", "id": "w1", "timestamp": "1765000000", "type": "text",
                          "text": {"body": "hi"},
                          "referral": {"source_type": "ad", "source_id": "AD9", "headline": "Book a demo",
                                       "body": "See Onebox answer your customers"}}]}}]}]}
    ev = parse_meta_event(payload)[0]
    assert ev["source_ad_id"] == "AD9" and ev["source_ad_text"] == "Book a demo | See Onebox answer your customers"


def test_no_ad_no_ad_text_and_long_ad_text_is_capped():
    assert ad_text(None, "  ") == ""
    assert len(ad_text("x" * 900)) == 500


def test_the_conversation_stores_the_ads_words_with_the_ad():
    d = db()
    ev = {"type": "dm", "external_thread_id": "U1", "source_ad_id": "AD1", "source_ad_text": "20% off"}
    cid = run(_upsert_conversation(d, WS, "A1", "instagram", ev, "I1"))
    conv = run(d[CONVERSATIONS].find_one({"_id": ObjectId(cid)}))
    assert conv["source_ad_id"] == "AD1" and conv["source_ad_text"] == "20% off"


def test_jane_is_told_the_chat_started_from_an_ad_and_what_it_said():
    assert agent.ad_source({}) == []
    assert agent.ad_source({"source_ad_text": "words but no ad id"}) == []
    src = agent.ad_source({"source_ad_id": "AD1", "source_ad_text": "20% off Date Biscuits"})[0]
    assert src["id"] == "ad:origin" and "tapping the business's ad" in src["text"] and "20% off" in src["text"]
    assert "wasn't shared" in agent.ad_source({"source_ad_id": "AD1"})[0]["text"]
    d = db()
    cid = run(seed_conv(d, text="I saw your ad", source_ad_id="AD1", source_ad_text="Free demo this week"))
    llm = Llm(cite="")
    suggest(d, cid, llm)
    assert any("Free demo this week" in s["text"] for s in llm.reply_prompts[0][1]["SOURCES"])


# ── Try it ───────────────────────────────────────────────────────────────────

def preview(d, message, history=None, llm=None):
    with patch("app.agents.inbox.site_knowledge.ensure_fresh", return_value=None), \
         patch("app.agents.inbox.site_knowledge.relevant", return_value=[]):
        return run(instructions.preview(d, WS, message, history, llm=llm or Llm()))


def test_a_preview_shows_the_reply_and_the_rule_it_followed_and_sends_nothing():
    d = db()
    rule = run(instructions.create(d, WS, {"text": PRICING}, "u1"))
    out = preview(d, "Can I get a discount?", [{"from": "customer", "text": "hi"}, {"from": "business", "text": "Hello!"}])
    assert out["reply"].startswith("It pays for itself")
    assert out["followed"] == [{"id": rule["id"], "text": PRICING}]
    assert out["would_send"] is True and out["held_because"] == ""
    assert run(d[MESSAGES].count_documents({})) == 0 and run(d[CONVERSATIONS].count_documents({})) == 0
    # A preview is not a real reply: it doesn't add to "followed N times".
    assert run(instructions.list_instructions(d, WS))[0]["followed_count"] == 0


def test_a_preview_of_a_refund_says_jane_would_hold_it():
    d = db()
    llm = Llm(cite="")

    async def refund_llm(system, user):
        if "You label" in system:
            return {**CLS, "intent": "complaint", "exclusions": ["refund"]}
        return await llm(system, user)
    out = preview(d, "I want my money back", llm=refund_llm)
    assert out["would_send"] is False and "Always reviewed" in out["held_because"] and out["holding_reply"]


def test_previews_need_a_message_and_are_limited_per_hour():
    d = db()
    with pytest.raises(instructions.InstructionError):
        preview(d, "   ")
    for _ in range(instructions.PREVIEWS_PER_HOUR):
        run(d[instructions.PREVIEWS].insert_one({"workspace_id": WS, "at": datetime.now(timezone.utc)}))
    with pytest.raises(instructions.InstructionError):
        preview(d, "hello")
