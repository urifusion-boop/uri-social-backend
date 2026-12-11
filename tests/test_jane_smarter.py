"""Smarter Jane (inbox agent v5), offline with fake models.

Live 2026-12-03: "How can I access Jane?" got "I've asked a member of our team to pick this up",
though the drafted answer was right at 90% confidence: the label step read Jane as a person."""
import asyncio
import re

from bson import ObjectId
from mongomock_motor import AsyncMongoMockClient

from app.agents.inbox import agent, learning, site_knowledge
from app.agents.inbox import situation as sit

CLS = {"intent": "product_question", "urgency": "normal", "sentiment": "neutral", "language": "en",
       "exclusions": [], "confidence": 95, "rationale": "", "emotion": "calm"}


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def _label(**over):
    async def llm(system, user):
        return {**CLS, **over}
    return llm


# ── The assistant-name trap ──────────────────────────────────────────────────

def test_a_question_about_jane_is_not_a_request_for_a_person():
    cls = _run(agent.classify("How can I access Jane?", [], _label(wants_human=True), ["Jane"], "Uri Social"))
    assert cls["wants_human"] is False


def test_a_model_saying_wants_human_needs_people_words_to_be_believed():
    assert _run(agent.classify("where do I start", [], _label(wants_human=True)))["wants_human"] is False
    assert _run(agent.classify("I want someone from your team to call me", [], _label(wants_human=True),
                               ["Jane"]))["wants_human"] is True


def test_explicit_requests_for_a_person_still_hand_off():
    for text in ("Can I speak to a human please?", "I want to talk to customer care", "Let me speak with the manager",
                 "Can I get a call from someone on your team?", "I want a real person"):
        assert re.search(sit._WANTS_HUMAN, text.lower()), text
        assert _run(agent.classify(text, [], _label(wants_human=False), ["Jane"]))["wants_human"] is True


def test_asking_if_jane_is_a_real_person_is_not_a_request():
    assert not re.search(sit._WANTS_HUMAN, "is jane a real person?")
    assert _run(agent.classify("Is Jane a real person?", [], _label(wants_human=False), ["Jane"]))["wants_human"] is False


# ── Settings Jane needs ──────────────────────────────────────────────────────

def test_names_links_and_goal_are_cleaned():
    s = agent.normalize_settings({"assistant_names": "Jane, URI ,jane,", "goal": " Get sign-ups ",
                                  "links": {"signup": "urisocial.com/signup", "booking": "javascript:alert(1)",
                                            "nonsense": "https://x.com", "pricing": "https://urisocial.com/pricing"}})
    assert s["assistant_names"] == ["Jane", "URI"] and s["goal"] == "Get sign-ups"
    assert s["links"] == {"signup": "https://urisocial.com/signup", "pricing": "https://urisocial.com/pricing"}


def test_links_and_names_become_citable_sources_so_links_can_be_shared():
    src = agent.settings_sources({"links": {"signup": "https://urisocial.com/signup"}, "assistant_names": ["Jane"]},
                                 "Uri Social")
    ids = [s["id"] for s in src]
    assert ids == ["link:signup", "playbook:assistant"]
    assert agent.foreign_contacts("Sign up at https://urisocial.com/signup", src) == []


def test_the_playbook_gives_jane_who_its_for_and_the_doubts_customers_raise():
    facts = {s["id"]: s["text"] for s in agent._profile_facts({
        "brand_name": "Uri", "ideal_customer_profile": "African SME owners",
        "customer_objections": ["Can AI understand my brand?"], "unique_selling_proposition": "All in one",
        "why_customers_choose_us": "Affordable"})}
    assert facts["playbook:for_whom"] == "African SME owners" and "Can AI" in facts["playbook:objections"]
    assert facts["playbook:usp"] == "All in one Affordable"


# ── Website knowledge ────────────────────────────────────────────────────────

PAGES = [("Pricing", "https://u.com/pricing", "Starter Plan N30,000 a month with 45 credits. Growth Plan N45,000. "
          "Pro Plan N75,000 with team collaboration."),
         ("Meet Jane", "https://u.com/jane", "Jane is the AI growth manager. Sign up, open Campaign Manager and "
          "click Create Campaign."),
         ("About", "https://u.com/about", "We are a Lagos company founded to help African businesses grow.")]


def test_the_right_passages_are_picked_for_the_message():
    chunks = [c for t, u, x in PAGES for c in site_knowledge.chunk_page(t, u, x)]
    top = site_knowledge.rank(chunks, "how much is the pro plan", k=1)
    assert top[0]["title"] == "Pricing"
    top = site_knowledge.rank(chunks, "how do i access jane", k=1)
    assert top[0]["title"] == "Meet Jane"
    src = site_knowledge.as_sources(site_knowledge.rank(chunks, "price of starter"))
    assert src[0]["id"] == "site:1" and src[0]["price_or_stock"] is True


def test_long_pages_are_split_on_sentences():
    text = " ".join(f"Sentence number {i} says something useful about the service." for i in range(60))
    chunks = site_knowledge.chunk_page("Long", "https://u.com/l", text)
    assert len(chunks) > 2 and all(len(c["text"]) <= site_knowledge.CHUNK_CHARS + 200 for c in chunks)
    assert all(c["text"].endswith(".") for c in chunks)


def test_the_crawlers_combined_text_is_split_back_into_pages():
    site = {"text": "=== PAGE (home): https://u.com/\nTITLE: Home\nHEADINGS: Grow | Sell\nWe help you grow.\n\n"
                    "=== PAGE (pricing): https://u.com/pricing\nTITLE: Pricing\nStarter N30,000."}
    pages = site_knowledge._pages_from(site)
    assert [p[0] for p in pages] == ["Home", "Pricing"] and "Starter N30,000" in pages[1][2]


def test_a_site_is_read_once_a_week_and_never_blocks(monkeypatch):
    db = AsyncMongoMockClient()["t_site"]
    started = []
    monkeypatch.setattr(agent, "schedule", lambda coro: (started.append(1), coro.close()))
    _run(site_knowledge.ensure_fresh(db, "ws", {"website": "www.u.com"}))
    assert started == [1]
    _run(db[site_knowledge.META].update_one({"workspace_id": "ws"}, {"$set": {
        "status": "ready", "read_at": site_knowledge._now(), "url": "www.u.com"}}))
    _run(site_knowledge.ensure_fresh(db, "ws", {"website": "www.u.com"}))
    assert started == [1]
    _run(site_knowledge.ensure_fresh(db, "ws2", {"website": ""}))
    assert started == [1]


# ── One stronger try before handing off ──────────────────────────────────────

def _draft_llm(draft: dict, model: str):
    async def llm(system, user):
        return {**CLS} if "You label" in system else dict(draft)
    llm.model = model
    return llm


def _think(llms, text="What platforms do you support?", settings=None, label=None):
    async def no_voice(intent):
        return None, []
    if label:
        llms = {**llms, "classify": label}
    return _run(agent.think(text, [], sources=[{"id": "faq:1", "label": "FAQ", "text": "Q: x A: y", "approved": True,
                                                  "price_or_stock": False}],
                            kind="dm", platform="instagram", business_name="Uri", profile=None,
                            settings={**agent.normalize_settings({}), **(settings or {})}, llms=llms, voice_for=no_voice))


UNSURE = {"reply": "Someone will confirm.", "action": "handoff", "handoff_reason": "not sure", "cited": [],
          "confidence": 40, "unanswered": ["platforms"]}
SURE = {"reply": "Instagram, Facebook, LinkedIn and TikTok.", "action": "answer", "cited": ["S1"], "confidence": 95,
        "unanswered": []}


def test_an_unsure_reply_gets_one_try_on_the_stronger_model():
    out = _think({"classify": _draft_llm(UNSURE, "luna"), "reply": _draft_llm(UNSURE, "luna"),
                  "escalate": _draft_llm(SURE, "gpt-5.4")})
    assert out["draft"]["text"].startswith("Instagram") and out["draft"]["escalated_from"] == "luna"


def test_a_sure_reply_is_never_escalated():
    called = []

    async def escalate(system, user):
        called.append(1)
        return SURE
    out = _think({"classify": _draft_llm(SURE, "luna"), "reply": _draft_llm(SURE, "luna"), "escalate": escalate})
    assert called == [] and "escalated_from" not in out["draft"]


def test_refunds_and_requests_for_a_person_are_not_escalated():
    called = []

    async def escalate(system, user):
        called.append(1)
        return SURE
    llms = {"classify": _draft_llm(UNSURE, "luna"), "reply": _draft_llm(UNSURE, "luna"), "escalate": escalate}
    _think(llms, "I want a refund", label=_label(exclusions=["refund"]))
    _think(llms, "Can I speak to a human please?", label=_label(wants_human=True))
    assert called == []


def test_a_worse_second_try_keeps_the_first():
    worse = {**UNSURE, "reply": ""}
    out = _think({"classify": _draft_llm(UNSURE, "luna"), "reply": _draft_llm(UNSURE, "luna"),
                  "escalate": _draft_llm(worse, "gpt-5.4")})
    assert out["draft"]["text"] == "Someone will confirm."


def test_the_prompt_carries_the_names_and_the_goal():
    seen = {}

    async def reply(system, user):
        if "You label" in system:
            return CLS
        seen["system"] = system
        return SURE
    _think({"classify": reply, "reply": reply, "escalate": None},
           settings={"assistant_names": ["Jane"], "goal": "Get them to sign up."})
    assert "Jane are the name(s)" in seen["system"] or "Jane is the name(s)" in seen["system"]
    assert "Get them to sign up." in seen["system"] and "site: sources" in seen["system"]


# ── Learning from the team ───────────────────────────────────────────────────

def test_the_teams_reply_is_kept_and_becomes_an_example():
    db = AsyncMongoMockClient()["t_learn"]
    conv_id = ObjectId()
    _run(db[agent.CONVERSATIONS].insert_one({"_id": conv_id, "workspace_id": "ws"}))
    row = _run(db[agent.CLASSIFICATIONS].insert_one({
        "workspace_id": "ws", "conversation_id": str(conv_id), "message_text": "Do you deliver to Abuja?",
        "draft": {"text": "Yes we do."}, "created_at": agent.now(), "outcome": None}))
    kind = _run(agent.record_outcome(db, "ws", str(conv_id), str(row.inserted_id),
                                     "Yes, Abuja in 3-5 days via GIG for N6,000."))
    assert kind == "edited"
    ex = _run(learning.examples(db, "ws", "can you deliver to abuja"))
    assert ex == [{"customer": "Do you deliver to Abuja?", "reply": "Yes, Abuja in 3-5 days via GIG for N6,000."}]


def test_unanswered_questions_become_suggested_faqs_most_asked_first():
    db = AsyncMongoMockClient()["t_gaps"]
    for text, sent in (("Do you ship to Ghana?", ""), ("do you ship to ghana", "Yes, in 7 days."),
                       ("Is parking available?", "")):
        _run(db[agent.CLASSIFICATIONS].insert_one({
            "workspace_id": "ws", "message_text": text, "draft": {"unanswered": True}, "created_at": agent.now(),
            "outcome": {"sent_text": sent} if sent else None}))
    gaps = _run(learning.gaps(db, "ws"))
    assert gaps[0]["count"] == 2 and gaps[0]["team_reply"] == "Yes, in 7 days." and len(gaps) == 2


# ── Leads ────────────────────────────────────────────────────────────────────

def test_a_buyer_becomes_a_new_lead_once(monkeypatch):
    db = AsyncMongoMockClient()["t_lead"]
    conv_id = ObjectId()
    _run(db[agent.CONVERSATIONS].insert_one({"_id": conv_id, "workspace_id": "ws", "lead_stage": ""}))

    async def fake_suggest(*a, **k):
        return {"conv": {"_id": conv_id, "lead_stage": ""}, "history": [], "target": {"id": "m1", "text": "I want the pro plan"},
                "classification": {**CLS, "intent": "purchase"}, "draft": {"text": ""}, "situation": "buying",
                "suggestion_id": str(ObjectId())}
    monkeypatch.setattr(agent, "suggest", fake_suggest)
    monkeypatch.setattr(agent, "verdict", lambda *a, **k: (False, "test"))

    async def nothing(*a, **k):
        return None
    monkeypatch.setattr(agent, "notify_needs_reply", nothing)
    _run(agent._process_inbound(db, "ws", str(conv_id), "m1", None, None, agent.normalize_settings({})))
    conv = _run(db[agent.CONVERSATIONS].find_one({"_id": conv_id}))
    assert conv["lead_stage"] == "new" and conv["lead_interest"] == "I want the pro plan"


# ── Round 2 (from the first quality-check run) ───────────────────────────────

def test_port_harcourt_is_a_place_not_a_court_case():
    assert agent.keyword_exclusions("Do you deliver to Port Harcourt?") == []
    assert agent.keyword_exclusions("I will take you to court") == ["legal"]
    assert agent.keyword_exclusions("pursue my order") == []


def test_a_price_question_pulls_the_passage_with_prices():
    chunks = [c for t, u, x in PAGES for c in site_knowledge.chunk_page(t, u, x)]
    assert site_knowledge.rank(chunks, "How much does it cost?", k=1)[0]["title"] == "Pricing"
    assert site_knowledge.rank(chunks, "anything under 35k?", k=1)[0]["title"] == "Pricing"


def _decide(draft_over, cls_over=None):
    settings = agent.normalize_settings({"auto_reply_enabled": True, "business_hours": {
        "days": {d: True for d in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")}, "open": "00:00", "close": "23:59"}})
    from datetime import timedelta
    conv = {"kind": "dm", "reply_window_expires_at": agent.now() + timedelta(hours=10)}
    draft = {"text": "Yes, we deliver to Abuja. A team member will confirm the exact date.", "sources": [{"id": "faq:1"}],
             "confidence": 95, "unanswered": True, "unverified": [], "foreign_contacts": [], "banned_words": [],
             "action": "answer", **draft_over}
    return agent.decide_auto_reply(settings, conv, {**CLS, **(cls_over or {})}, draft, 0, False)


def test_a_useful_partial_answer_goes_out_and_a_draft_that_cant_help_waits():
    assert _decide({}) == (True, "")
    assert _decide({"action": "handoff"})[0] is False
    no_action = _decide({"action": None})
    assert no_action == (False, "No approved FAQ answers what they asked")


def test_the_prompt_forbids_invented_negatives_and_pitching_at_a_thumbs_up():
    p = agent._DRAFT_SYSTEM
    assert "ONLY when a source says so" in p and "polite no first" in p and "not a pitch" in p


# ── Round 3 (second quality-check run) ───────────────────────────────────────

RANGE = {"id": "playbook:price_range", "label": "Brand Playbook · Price range", "text": "N15,000 to N100,000",
         "approved": False, "price_or_stock": True}
SITE_PRICE = {"id": "site:1", "label": "Website · Pricing", "text": "Starter N30,000", "approved": False,
              "price_or_stock": True}


def test_the_playbook_price_range_only_answers_a_price_question_nothing_else_answers():
    ids = lambda src: [s["id"] for s in src]
    assert ids(agent.prune_price_range([RANGE], "Is it worth it for a restaurant?")) == []
    assert ids(agent.prune_price_range([RANGE], "How much does it cost?")) == ["playbook:price_range"]
    assert ids(agent.prune_price_range([RANGE, SITE_PRICE], "How much does it cost?")) == ["site:1"]


def test_return_policy_questions_and_injections_are_spelled_out_in_the_prompts():
    assert "is not a refund request" in agent._CLASSIFY_SYSTEM
    assert "say plainly and politely that you can't" in agent._DRAFT_SYSTEM


def test_the_owners_website_link_wins_over_the_playbook():
    profile = {"website": "www.urisocial.com"}
    assert site_knowledge.website_of(profile) == "www.urisocial.com"
    assert site_knowledge.website_of(profile, {"links": {"website": "https://urisocial.com"}}) == "https://urisocial.com"


def test_a_price_question_that_names_nothing_still_finds_the_price_list():
    pages = [{"title": t, "url": "u", "text": x} for t, x in (
        ("About our service", "Know about our service. Our service helps you. Fund ads from ₦5,000 for the service."),
        ("Service FAQ", "What is the service? The service posts for you. A ₦5,000 budget runs the service ads."),
        ("How the service works", "To know about the service, sign up. Service ads start at ₦5,000."),
        ("Plans", "Starter ₦30,000 monthly. Growth ₦45,000 monthly. Pro ₦75,000 monthly."))]
    top = site_knowledge.rank(pages, "I want to know about your service How much is it?")
    assert len(top) == 3 and any(p["title"] == "Plans" for p in top)
