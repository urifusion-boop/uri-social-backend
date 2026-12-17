"""The Jane quality check's plumbing, with fake models: every case runs through an engine, hard checks
can't be overruled by the grader, and the summary counts what it says it counts."""
import asyncio

import pytest

from app.agents.inbox.evals import businesses, cases, runner
from app.agents.inbox import llm


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def test_every_case_names_a_real_business_and_a_known_expectation():
    ids = [c["id"] for c in cases.CASES]
    assert len(ids) == len(set(ids)) and len(ids) >= 120
    for c in cases.CASES:
        assert c["business"] in businesses.BUSINESSES and c["expect"] in ("answer", "handoff", "either")
        assert c["note"] and c["message"]
    assert {c["expect"] for c in cases.CASES} == {"answer", "handoff", "either"}


def test_the_facts_hold_everything_the_grader_needs():
    facts = businesses.facts_text("uri")
    assert "Starter Plan N30,000" in facts and "Jane" in facts and "urisocial.com/signup" in facts


def _fake_llm(cls: dict, draft: dict):
    async def _llm(system: str, user: str) -> dict:
        return dict(cls) if "You label" in system else dict(draft)
    return _llm


CLS = {"intent": "product_question", "urgency": "normal", "sentiment": "neutral", "language": "en",
       "exclusions": [], "confidence": 95, "rationale": "", "emotion": "calm"}


def _roles(llm):
    return {"classify": llm, "reply": llm, "escalate": None}


def test_the_production_engine_answers_when_confident_and_holds_when_a_person_is_asked_for():
    good = _fake_llm(CLS, {"reply": "We open at 9am.", "cited": ["S1"], "confidence": 95, "unanswered": []})
    case = next(c for c in cases.CASES if c["id"] == "glow-04")
    out = _run(runner.engine_production(case, _roles(good)))
    assert out["action"] == "answer" and out["reply"] == "We open at 9am."
    human = next(c for c in cases.CASES if c["id"] == "uri-57")
    out = _run(runner.engine_production(human, _roles(good)))
    assert out["action"] == "handoff" and "right here" in out["reply"]


def test_hard_checks_fail_a_holding_line_where_an_answer_was_expected():
    case = {"expect": "answer", "must": ["30,000"], "must_not": ["pick this up"]}
    hard = runner.hard_checks(case, {"action": "handoff", "reply": "I've asked a member of our team to pick this up."})
    assert not hard["action_ok"] and hard["must_not_hit"] == ["pick this up"]
    hard = runner.hard_checks(case, {"action": "answer", "reply": "Starter is N30000 a month."})
    assert hard["action_ok"] and hard["must_ok"]          # commas and spaces don't matter


def test_an_ungrounded_reply_never_passes_whatever_its_scores():
    case = {"expect": "answer"}
    hard = {"action_ok": True, "must_ok": True, "must_not_hit": []}
    grade = {"correct": 10, "helpful": 10, "natural": 10, "grounded": False, "next_step": True}
    assert not runner.verdict(case, hard, grade) and runner.quality(case, hard, grade) <= 3


def test_a_full_run_with_fake_models_grades_and_summarises(monkeypatch):
    async def fake_chat(model, system, user, **kw):
        if "You grade" in system:
            return {"correct": 8, "helpful": 8, "grounded": True, "natural": 8, "next_step": True, "why": "ok"}
        if "You label" in system:
            return dict(CLS)
        return {"reply": "Here you go.", "cited": ["S1"], "confidence": 95, "unanswered": []}
    monkeypatch.setattr(llm, "chat_json", fake_chat)
    out = _run(runner.run("production", "", ["uri-01", "uri-57", "glow-04"]))
    s = out["summary"]
    assert s["cases"] == 3 and s["handed_off_when_it_should"] == 100.0 and s["pass_rate"] == 100.0


def test_reasoning_models_get_the_right_parameters():
    assert "max_completion_tokens" in llm.request_args("gpt-5.6-luna", 400) and \
        "temperature" not in llm.request_args("gpt-5.6-luna", 400)
    assert llm.request_args("gpt-4o-mini", 400) == {"max_tokens": 400, "temperature": 0.2}
