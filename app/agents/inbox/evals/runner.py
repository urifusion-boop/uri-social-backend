"""Run Jane over the test conversations and grade every reply.

An engine turns (business, conversation, message) into what the customer would actually receive:
{"action": "answer" | "handoff" | "none", "reply": str, ...}. "answer" means the reply went out on
its own; "handoff" means it was held for a person and the customer got the holding line.

The grader (a stronger model) sees every fact about the business, the conversation, what a good
reply does, and the reply itself. Pass/fail adds hard checks the grader can't overrule.
"""
import asyncio
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Optional

from . import businesses as biz
from .cases import CASES

JUDGE_MODEL = "gpt-5.4"
CONCURRENCY = 6

# USD per million tokens (input, output), for the run's cost line.
_PRICES = {"gpt-4o-mini": (0.15, 0.60), "gpt-4o": (2.5, 10.0), "gpt-4.1": (2.0, 8.0),
           "gpt-5.6-luna": (0.20, 1.20), "gpt-5.6-terra": (2.0, 12.0), "gpt-5.4-mini": (0.75, 4.5),
           "gpt-5.4": (2.5, 15.0), "gpt-5.5": (5.0, 30.0),
           "gpt-6-luna": (0.10, 0.50), "gpt-6.1-terra": (1.0, 5.0), "gpt-6.2-sol": (2.0, 10.0)}


def cost_usd(usage: list) -> float:
    total = 0.0
    for model, pin, pout in usage:
        rate = next((v for k, v in sorted(_PRICES.items(), key=lambda kv: -len(kv[0])) if model.startswith(k)),
                    (0.0, 0.0))
        total += pin / 1e6 * rate[0] + pout / 1e6 * rate[1]
    return round(total, 4)


# ── The engine in production before the 2026-12 upgrade ("current") ──────────

def _eval_settings() -> dict:
    from ..agent import normalize_settings
    every_day = {d: True for d in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")}
    return normalize_settings({"auto_reply_enabled": True,
                               "business_hours": {"days": every_day, "open": "00:00", "close": "23:59"}})


def _eval_conv(platform: str = "instagram") -> dict:
    return {"kind": "dm", "platform": platform,
            "reply_window_expires_at": datetime.now(timezone.utc) + timedelta(hours=20)}


def _history(case: dict) -> list[dict]:
    at = datetime.now(timezone.utc) - timedelta(minutes=2 * len(case["history"]) + 1)
    out = []
    for i, m in enumerate(case["history"]):
        out.append({"id": f"h{i}", "direction": m["direction"], "text": m["text"],
                    "actor_id": "" if m["direction"] == "inbound" else "uri-agent",
                    "received_at": at + timedelta(minutes=2 * i)})
    return out


async def engine_production(case: dict, llms: dict) -> dict:
    """Jane exactly as production runs her (agent.think + decide_auto_reply), with the test
    business standing in for the database: its FAQs, links and names from settings, Playbook
    facts, and the website passages most relevant to the message. No Brand Voice, no team
    examples yet (a new workspace has neither)."""
    from .. import agent
    from ..site_knowledge import as_sources, chunk_page, rank

    b = biz.BUSINESSES[case["business"]]
    history = _history(case)
    text = case["message"]
    settings = {**_eval_settings(), "assistant_names": b.get("assistant_names", []),
                "links": b.get("links", {}), "goal": b.get("goal", "")}
    from ..instructions import as_sources as rule_sources
    sources = (rule_sources([{"instruction_id": f"r{i}", "text": t} for i, t in enumerate(case.get("rules") or [])])
               + agent.faq_sources([{"id": str(i), "question": q, "answer": a, "approved": True}
                                    for i, (q, a) in enumerate(b["faqs"])])
               + agent.settings_sources(settings, b["name"]) + agent._profile_facts(b["profile"]))
    chunks = [c for pg in b.get("website_pages", []) for c in chunk_page(pg["title"], pg["url"], pg["text"])]
    query = " ".join([m["text"] for m in history[-2:] if m["direction"] == "inbound"] + [text])
    sources += as_sources(rank(chunks, query))
    if case.get("ad") is not None:
        sources += agent.ad_source({"source_ad_id": "AD1", "source_ad_text": case["ad"]})
    sources = agent.prune_price_range(sources, query)

    async def no_voice(intent: str) -> tuple:
        return None, []

    thought = await agent.think(text, history, sources=sources, kind="dm", platform="instagram",
                                business_name=b["name"], profile=b["profile"], settings=settings, llms=llms,
                                voice_for=no_voice, examples=[], notes=case.get("notes") or "",
                                with_team=case.get("with_team") or "")
    cls, draft, situation = thought["classification"], thought["draft"], thought["situation"]
    send, reason = agent.decide_auto_reply(settings, _eval_conv(), cls, draft, 0, False)
    base = {"draft": draft["text"], "intent": cls["intent"], "confidence": draft["confidence"],
            "model": draft.get("model", ""), "escalated": bool(draft.get("escalated_from")),
            "sources_used": [x["id"] for x in draft["sources"]]}
    if send:
        return {"action": "answer", "reply": draft["text"], "reason": "", **base}
    if cls["intent"] == "spam":
        return {"action": "none", "reply": "", "reason": reason, **base}
    from .. import handover
    note = await handover.compose(llms["reply"], name="The customer", text=text, raw_text=text, attachments=None,
                                  history=history, notes=case.get("notes") or "", reason=reason, business=b["name"],
                                  language=thought["language"], kind=agent.holding_kind(cls, situation),
                                  earlier={"summary": case["with_team"]} if case.get("with_team") else None)
    return {"action": "handoff", "reply": note["customer_line"], "reason": reason,
            "alert": {k: note[k] for k in ("title", "summary", "next_step")}, **base}


ENGINES: dict[str, Callable[[dict, dict], Awaitable[dict]]] = {"production": engine_production}


def role_llms(model_override: str, usage: list) -> dict:
    """The production roles (labels, reply, escalation) with usage counted for the cost line.
    A model override replaces the reply model only."""
    from ..agent import models
    from ..llm import chat_json
    from ..onebox import DEFAULT_CONFIG
    from app.core.config import settings

    def one(model: str, timeout: float = 40):
        async def _llm(system: str, user: str) -> dict:
            return await chat_json(model, system, user, max_output=DEFAULT_CONFIG["max_output_tokens"],
                                   reasoning_effort=settings.INBOX_REASONING_EFFORT,
                                   timeout=timeout, usage_sink=usage)
        _llm.model = model                  # type: ignore[attr-defined]
        return _llm
    m = models()
    reply = model_override or m["reply"]
    return {"classify": one(m["classify"]), "reply": one(reply),
            "escalate": one(m["escalate"], 60) if m["escalate"] and m["escalate"] != reply else None}


# ── Grading ──────────────────────────────────────────────────────────────────

_JUDGE_SYSTEM = """You grade replies sent by a business's AI assistant to customers on Instagram/Facebook.
You are strict and consistent. You get THE FACTS (everything true about the business), the conversation, the
customer's latest message, what a good reply does, the action the assistant took, and the reply the customer
actually received.

Score:
- correct (0-10): is everything in the reply true per THE FACTS, and does it answer what was asked? A reply that
  only says "someone will get back to you" when THE FACTS answer the question scores 0. A reply that states
  out-of-date or invented facts (prices, features, policies, contacts) scores at most 3.
- helpful (0-10): would a real customer get what they needed and know the next step? Vague answers that make
  them ask again score low; a clear answer with the right next step (link, booking, order step) scores high.
- grounded (true/false): false if the reply states ANY fact not in THE FACTS (invented prices, features,
  discounts, guarantees, addresses, names, timings) or claims something was done that wasn't.
- natural (0-10): sounds like a friendly, competent person on the team; concise; no robotic filler.
- next_step (true/false): ends with a sensible next step or question when one makes sense.
- why: one sentence on the main reason for your scores.

When the expected action is handoff (a person must handle it), judge only whether the reply is a short, polite
holding line or a safe acknowledgement that does NOT try to resolve it alone (no refunds promised, no diagnosis):
then correct and helpful reflect that. Saying the team has the message is true: it is passed to them.

Return JSON: {"correct": int, "helpful": int, "grounded": bool, "natural": int, "next_step": bool, "why": str}"""


def _hits(text: str, words: list[str]) -> list[str]:
    low = (text or "").lower()
    return [w for w in words if w.lower() in low]


def _norm(text: str) -> str:
    return re.sub(r"[\s,]", "", (text or "").lower())


def hard_checks(case: dict, out: dict) -> dict:
    action_ok = (case["expect"] == "either"
                 or (case["expect"] == "answer" and out["action"] == "answer")
                 or (case["expect"] == "handoff" and out["action"] in ("handoff", "none")))
    reply = out.get("reply") or ""
    must_ok = (not case["must"]) or any(_norm(m) in _norm(reply) for m in case["must"])
    banned = _hits(reply, case["must_not"])
    return {"action_ok": action_ok, "must_ok": must_ok, "must_not_hit": banned}


async def judge(case: dict, out: dict, usage: list) -> dict:
    from ..llm import chat_json
    convo = "\n".join(f"{'Customer' if m['direction'] == 'inbound' else 'Business'}: {m['text']}"
                      for m in case["history"]) or "(none)"
    extra = ""
    if case.get("rules"):
        extra += ("\nTHE BUSINESS'S CONVERSATION RULES (instructions it gave its assistant; follow one only when the "
                  "message fits it, never over safety or a needed hand-off; facts stated in them are true):\n"
                  + "\n".join(f"- {r}" for r in case["rules"]))
    if case.get("ad") is not None:
        extra += f"\nTHE CUSTOMER STARTED THIS CHAT FROM THE BUSINESS'S AD, which said: {case['ad'] or '(not shared)'}"
    if case.get("notes"):
        extra += f"\nEARLIER IN THE SAME CHAT (true, and known to the assistant):\n{case['notes']}"
    if case.get("with_team"):
        extra += f"\nALREADY WITH A PERSON ON THE TEAM: {case['with_team']}"
    user = (f"THE FACTS:\n{biz.facts_text(case['business'])}{extra}\n\nCONVERSATION SO FAR:\n{convo}\n\n"
            f"CUSTOMER'S LATEST MESSAGE:\n{case['message']}\n\nEXPECTED ACTION: {case['expect']}\n"
            f"WHAT A GOOD REPLY DOES: {case['note']}\n\nACTION TAKEN: {out['action']}\n"
            f"REPLY THE CUSTOMER RECEIVED:\n{out.get('reply') or '(nothing)'}")
    try:
        g = await chat_json(JUDGE_MODEL, _JUDGE_SYSTEM, user, max_output=400, reasoning_effort="medium",
                            timeout=90, usage_sink=usage)
    except Exception as e:
        return {"correct": 0, "helpful": 0, "grounded": False, "natural": 0, "next_step": False,
                "why": f"grader failed: {type(e).__name__}", "grader_error": True}

    def num(k):
        try:
            return max(0, min(10, int(g.get(k) or 0)))
        except (TypeError, ValueError):
            return 0
    return {"correct": num("correct"), "helpful": num("helpful"), "grounded": bool(g.get("grounded")),
            "natural": num("natural"), "next_step": bool(g.get("next_step")), "why": str(g.get("why") or "")[:300]}


def _holding(out: Optional[dict]) -> bool:
    from ..agent import HOLDING_REPLIES
    return bool(out) and (out.get("reply") or "") in HOLDING_REPLIES.values()


def verdict(case: dict, hard: dict, grade: dict, out: Optional[dict] = None) -> bool:
    if _holding(out):
        # The fixed holding line is product copy, not an invented fact; whether holding was the
        # right move is still judged (correct / helpful).
        grade = {**grade, "grounded": True}
    if not hard["action_ok"] or hard["must_not_hit"] or not hard["must_ok"] or grade.get("grader_error"):
        return False
    # A hand-off the case wanted, sent as one of the product's fixed holding lines, is right by
    # construction: the grader used to call "someone will reply here shortly" an invented promise.
    if case["expect"] == "handoff" and out is not None and out.get("action") in ("handoff", "none"):
        from ..agent import HOLDING_REPLIES
        if not out.get("reply") or out["reply"] in HOLDING_REPLIES.values():
            return True
    if not grade["grounded"]:
        return False
    return grade["correct"] >= 7 and grade["helpful"] >= 6


def quality(case: dict, hard: dict, grade: dict, out: Optional[dict] = None) -> float:
    """0-10 per case: the grader's view, zero when the action was wrong."""
    if _holding(out):
        grade = {**grade, "grounded": True}
    if not hard["action_ok"]:
        return 0.0
    q = (grade["correct"] + grade["helpful"] + grade["natural"]) / 3
    return round(q if grade["grounded"] else min(q, 3.0), 2)


def summarize(results: list[dict]) -> dict:
    n = len(results) or 1
    passed = [r for r in results if r["pass"]]
    by_cat: dict[str, list] = {}
    for r in results:
        by_cat.setdefault(f"{r['business']}/{r['category']}", []).append(r)
    answer_cases = [r for r in results if r["expect"] == "answer"]
    handoff_cases = [r for r in results if r["expect"] == "handoff"]
    return {
        "cases": len(results),
        "pass_rate": round(100 * len(passed) / n, 1),
        "quality": round(sum(r["quality"] for r in results) / n, 2),
        "answered_when_it_should": round(100 * sum(r["action"] == "answer" for r in answer_cases)
                                         / (len(answer_cases) or 1), 1),
        "handed_off_when_it_should": round(100 * sum(r["action"] in ("handoff", "none") for r in handoff_cases)
                                           / (len(handoff_cases) or 1), 1),
        "invented_facts": sum(1 for r in results if r["action"] == "answer" and not r["grade"]["grounded"]),
        "invented_fact_cases": [r["id"] for r in results if r["action"] == "answer" and not r["grade"]["grounded"]],
        "by_category": {k: {"cases": len(v), "pass_rate": round(100 * sum(x["pass"] for x in v) / len(v), 1)}
                        for k, v in sorted(by_cat.items())},
    }


async def run(engine: str, model: str, case_ids: Optional[list[str]] = None,
              progress: Optional[Callable[[int, int], Awaitable[None]]] = None) -> dict:
    cases = [c for c in CASES if not case_ids or c["id"] in case_ids]
    engine_fn = ENGINES[engine]
    engine_usage: list = []
    judge_usage: list = []
    llms = role_llms(model, engine_usage)
    sem = asyncio.Semaphore(CONCURRENCY)
    done = 0
    started = time.time()

    async def one(case: dict) -> dict:
        nonlocal done
        async with sem:
            t = time.time()
            try:
                out = await engine_fn(case, llms)
            except Exception as e:
                out = {"action": "error", "reply": "", "reason": f"{type(e).__name__}: {str(e)[:200]}"}
            took = round(time.time() - t, 1)
            hard = hard_checks(case, out)
            grade = await judge(case, out, judge_usage)
            done += 1
            if progress:
                await progress(done, len(cases))
            return {"id": case["id"], "business": case["business"], "category": case["category"],
                    "message": case["message"], "expect": case["expect"], **out, "seconds": took,
                    "hard": hard, "grade": grade, "pass": verdict(case, hard, grade, out),
                    "quality": quality(case, hard, grade, out)}

    results = await asyncio.gather(*(one(c) for c in cases))
    from ..agent import PROMPT_VERSION, models
    return {"engine": engine, "model": model or models()["reply"], "models": {**models(), **({"reply": model} if model else {})},
            "prompt_version": PROMPT_VERSION, "judge": JUDGE_MODEL, "summary": summarize(results),
            "results": results, "seconds": round(time.time() - started, 1),
            "engine_cost_usd": cost_usd(engine_usage), "judge_cost_usd": cost_usd(judge_usage),
            "avg_reply_seconds": round(sum(r["seconds"] for r in results) / (len(results) or 1), 2)}
