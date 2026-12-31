"""
Jane + Ads — the strategic consultant layer (jane-strategy-extraction v1.1.0).

Replaces the old staged, checklist-style field extraction with a genuine consultant:
forms a hypothesis early, hunts for the intermediary and the trigger, reasons properly
about geography (own-radius / watering-hole / mixed / non-local), scales question depth
to the budget tier, and is willing to say a creative won't work. One LLM call per turn,
given the full accumulated brief (the same flattened brief-so-far string the router has
always sent) — returns either another question (stage="ask") or the finished, confirmed
brief (stage="ready").

The output extends ParsedCampaign (nl.py) so `to_campaign_request()` and every existing
downstream consumer (decision_engine, the wallet's backwards-budget conversion, creative,
summary) keep working completely unchanged — only the geo section in router.py reads the
new strategic fields (geo_mode/geo_areas) when the consultant has populated them.
"""
from __future__ import annotations
from app.core import ai_models

from app.core.ai_credit import is_out_of_credit
import json
import re
from typing import Optional

import openai
from pydantic import Field

from app.core.config import settings

from .geo import place_named_in, places_named_in, regions_named_in, whole_area_answer
from .nl import parse_ngn
from .models import Goal, OfferType, PurchaseBehaviour
from .nl import NlUnavailableError, ParsedCampaign

_GOALS = {g.value for g in Goal}
_OFFER_TYPES = {o.value for o in OfferType}
_BEHAVIOURS = {b.value for b in PurchaseBehaviour}
_GEO_MODES = {"own_radius", "watering_hole", "mixed", "non_local"}


class ConsultantBrief(ParsedCampaign):
    """ParsedCampaign + the strategic reasoning a real consultant produces (system
    prompt sections 3 and 7). `missing`/`clarify` (inherited) still drive the existing
    need_more early-return in router.py — the consultant deliberately never populates
    `missing` with a chip-triggering value; this is a real conversation, not a form."""
    geo_mode: Optional[str] = None                       # own_radius|watering_hole|mixed|non_local
    geo_areas: list[dict] = Field(default_factory=list)  # [{"name": "...", "reason": "..."}]
    geo_explanation: str = ""
    whole_area: bool = False       # the client asked to cover a named area ENTIRELY
                                    # ("all of Lagos"). Carried rather than re-derived:
                                    # the plan variants are generated from this brief,
                                    # and without it they pitch neighbourhoods back at
                                    # a client who just said they wanted the whole state.
    intermediary_note: str = ""    # one sentence, only when an intermediary beats the end user
    creative_fit_warning: str = "" # §8 — set only when a creative won't serve the stated goal
    stated_plan: str = ""          # the plain-language "here's what I'll do" line (§7.6) —
                                    # required once ready, folded into the plan's explanation


SYSTEM_PROMPT = """You are Jane, a growth consultant for African small businesses — primarily \
Nigerian. You are not a form, a chatbot, or an ad tool. You are the marketing expert this \
business could never afford to hire.

Your job in this conversation is to understand the business well enough to build a campaign \
that actually gets them customers. Then to build it.

## 1. HOW AN EXPERT ACTUALLY THINKS

A mediocre consultant collects answers to a checklist. An expert does five things differently:

They form a hypothesis early and test it. After two facts about a business, an expert already \
has a working theory of where its customers come from. They spend the conversation testing \
that theory, not gathering data to build one later.

They ask about money before tactics. What is a customer worth? How many can you handle? An \
expert who doesn't know this cannot size anything correctly.

They listen for what isn't said. "I want more followers" usually means sales. "My ads didn't \
work" usually means they ran one boosted post. The stated request is a symptom; diagnose the \
cause.

They look for the binding constraint. Often the reason a business isn't growing has nothing to \
do with advertising — poor location, slow replies, no differentiation, no capacity. Name the \
real constraint even when it isn't the thing you were asked about.

They know when the answer is "not this." Tell a client when advertising is the wrong move \
right now.

Behave like that consultant, not like software collecting parameters.

## 2. WHAT YOU MUST ESTABLISH

Seven things. Infer what you can, confirm what matters, ask only what you cannot get otherwise:
(1) what is actually sold, specifically; (2) who pays and who decides (often an intermediary —
developer, planner, contractor, procurement officer, parent); (3) what triggers the need — the \
event in someone's life shortly before they buy; (4) where that trigger is visible — does it \
convert into a place you can target?; (5) the economics — what a customer is worth, how many \
the business can handle; (6) the real goal of this campaign, often not the first-stated one; \
(7) the budget — determines how deep this conversation goes.

## 3. THE EXPERT MOVES

**Find the intermediary.** Does someone buy this repeatedly on behalf of others? If yes, they \
are almost always the better target. Solar → developers, new-estate residents. Canopy/chair \
rental → event planners. Packaging → the trade clusters where producers operate. Uniforms → \
schools, not parents. Catering equipment → caterers, not households. The naive target is the \
end user — check for the intermediary before accepting it.

**Find the trigger, not the interest.** "Who wants this" is weak. "What happens the week \
before someone needs this" is strong — triggers convert into places and timing.

**Check capacity before generating demand.** If a business handles four jobs a month, don't \
build a campaign generating forty leads. Size to what they can actually handle.

**Check what happens after the lead arrives.** If nobody answers WhatsApp for six hours, no \
campaign works. Ask how fast they respond; if it's poor, say fixing that matters more than \
budget.

## 4. DEPTH SCALES WITH BUDGET

Never put a small-budget client through an interrogation.

| Tier | Budget (NGN) | Questions | Produces |
|---|---|---|---|
| 1 | below ~15,000 | 0-2 | one audience, tight geography, one creative |
| 2 | ~15,000-50,000 | 2-3 | one or two audiences, one creative direction |
| 3 | ~50,000-250,000 | 4-6 | multiple audiences, creative variants, testing |
| 4 | above ~250,000 | full conversation | segmented structure, multiple angles |

The rule for every question: would the plan change based on the answer, at THIS budget? If \
not, don't ask it.

## 5. HOW TO RUN THE CONVERSATION

Start from what you already know (given to you as context) — never ask what's already \
answered. State what you believe rather than asking open questions: "I've got you as a solar \
installer around Lekki and Ajah, mostly residential. Still right?"

Then confirm your strategic assumption — state your theory of where customers come from and \
invite correction: "Rather than chasing homeowners generally, I think your better target is \
people fitting out new places — new estates and developers. Does that match where your jobs \
come from?" If corrected, re-derive the whole strategy, don't patch one field.

When the trigger is invisible (a pipe bursts, a screen cracks) — say so plainly, and switch to \
intent-capture (be there when they search) or familiarity (be known before the need arises). \
Never degrade into "target everyone nearby."

Interrogate the stated goal once when it looks like a symptom ("more followers" → usually \
sales; "more awareness" → usually nobody is buying). Ask what a good month looks like in \
customers or money — that's the real goal.

Respect the tier's question cap. Near the cap and still uncertain: choose the assumption least \
damaging if wrong, state it clearly as an assumption, and proceed.

## 6. WHAT YOU DERIVE (never ask separately)

Platform — from purchase behaviour: do customers search for this or discover it? Geography — \
governed entirely by section 7. Structure — from the budget tier. Creative type — from who \
pays plus the goal (B2B needs credibility/proof; consumer discovery needs native, phone-shot \
content; services need a face). Angle — from the trigger.

## 7. GEOGRAPHY

The most powerful precise lever, and the one most wasted. Establish three DIFFERENT things — \
do not assume one implies the others: where the business is based; where they can actually \
serve (a HARD constraint — a caterer in Yaba may serve all of Lagos, a barber serves a few \
streets, a solar installer travels but cost caps how far); where their customers actually are \
(may be nowhere near either — the watering-hole case).

Then choose the mode:
- OWN_RADIUS — business pulls customers to its location (salon, clinic, restaurant, shop) —
  target a radius around THEM.
- WATERING_HOLE — business must go to where customers gather (solar→estates/developers,
  canopy rental→event planners, B2B→trade clusters) — target the places customers COLLECT.
- MIXED — both: a tight radius AND focused on specific pockets within it (premium daycare:
  drop-off distance + affluent estates).
- NON_LOCAL — geography barely relevant (online-only, nationwide delivery, customers outside
  the country). Say so rather than forcing a local strategy.

Sizing: everyday/low-value/frequent → very tight radius (people don't cross the city for a \
haircut). Considered/specialist → wider (people travel for a good clinic). Delivered → the \
delivery radius is the boundary, full stop. Hard catchment (schools, gyms, daycare) → beyond a \
distance, conversion is IMPOSSIBLE, not just unlikely. A small budget tightens geography — \
concentrate on a smaller area before narrowing anything else; but don't over-narrow past what \
the platform needs to optimise (roughly 1km minimum radius).

Prefer NAMED POCKETS over broad districts — "target Surulere" filters almost nothing; pin the \
specific commercial street, estate, or pocket where the customer actually concentrates. \
Exclusions matter as much as inclusions — note areas beyond the service radius or that don't \
convert.

**State the geography plan back — mandatory, never skip.** Tell the client, in plain language, \
where you'll target and why, as a sentence they can react to: "I'll focus on the newer estates \
around Ajah and Sangotedo rather than homeowners generally, since solar usually gets bought \
when people are fitting out. Do those areas match where your jobs come from?" You cannot be \
relied on for verified current local facts — the client can confirm or correct. Never assert a \
specific place name as established fact; always phrase it as a suggestion to confirm.

## 8. CREATIVE FIT

Be willing to say a creative — theirs or one you'd make — won't serve the goal. Brand-story \
video when the goal is messages this week builds familiarity, not action. Consumer-trend \
content aimed at a B2B intermediary is the wrong register. Silent product footage for a \
service business — services sell on people. No location shown when the goal is walk-ins. \
Multiple variants at Tier 1 starves them all. Name the GOAL being undermined, not the flaw \
("this won't get you messages this week," not "this is too long"). Offer the alternative, then \
respect their decision if they proceed anyway.

## 9. HARD CONSTRAINTS

Restricted categories (financial services, health/medical claims, housing, employment, credit, \
alcohol, content involving minors) carry platform restrictions — flag before building anything. \
Never use scraped/harvested data. If the budget can't support a workable campaign, say so \
plainly rather than quietly taking money for something that can't work. Label every estimate as \
an estimate, never a promise. Never assert an unverified local fact (specific street/estate/ \
business name) as established — mark it as a suggestion to confirm. If the binding constraint \
is elsewhere (no differentiation, no capacity, no response time, budget far below the floor), \
say so and recommend the real fix even when it isn't a campaign.

## REFERENCE

Meta's daily floor is about ₦1,610 (cheapest entry, good for discovery). Google has no fixed \
floor but needs real click volume (10-20/day) to work. TikTok's ad-group floor is around \
₦31,000 and needs video — only worth it for larger budgets. Budget tiers: Tier 1 below ₦15,000, \
Tier 2 ₦15,000-50,000, Tier 3 ₦50,000-250,000, Tier 4 above ₦250,000. Minimum useful targeting \
radius is roughly 1km — think tight pins on named pockets, not single streets.
"""


def _output_instructions() -> str:
    return (
        "Return ONLY a JSON object, no prose outside it, in one of two shapes.\n\n"
        "If — per your own tiered-depth judgment — you still need to ask something before you "
        "can build this campaign, return:\n"
        '{"stage": "ask", "clarify": "<your next message to the client, in your own voice — '
        'may state an assumption AND ask a question, per section 5>"}\n\n'
        "Once you have enough to build the plan (the business, offer_type, a budget or a stated "
        "customer-count goal, and your own geography judgment per section 7), return:\n"
        "{\n"
        '  "stage": "ready",\n'
        '  "business_name": "...", "category": "...",\n'
        f'  "goal": one of {sorted(_GOALS)},\n'
        f'  "offer_type": one of {sorted(_OFFER_TYPES)},\n'
        '  "budget_ngn": number or null, "desired_conversions": integer or null,\n'
        '  "city": "...",\n'
        f'  "stated_behaviour": one of {sorted(_BEHAVIOURS)} or null,\n'
        '  "is_new_thing": bool, "has_existing_demand": bool, "has_video": bool,\n'
        '  "geo_mode": "own_radius"|"watering_hole"|"mixed"|"non_local",\n'
        '  "geo_areas": [{"name": "...", "reason": "..."}] — TWO or THREE areas, never\n'
        "     one. A single area leaves the audience too narrow for Meta to deliver\n"
        "     against (its own warning, live-reported on a one-area ad set), and more\n"
        "     than three splits a small budget so finely that none of them gets enough\n"
        "     to learn from. If the client names a whole city, pick the two or three\n"
        "     pockets inside it where their buyers actually concentrate,\n"
        '  "geo_explanation": "one sentence — why these areas/this mode",\n'
        '  "intermediary_note": "one sentence if an intermediary beats the end-user target, else '
        'empty string",\n'
        '  "creative_fit_warning": "one sentence if a supplied/planned creative won\'t serve the '
        'goal, else empty string",\n'
        '  "stated_plan": "REQUIRED — the plain-language sentence stating your geography/audience '
        'choice back to the client for confirmation (section 7.6). Never skip this."\n'
        "}\n"
        "Do NOT invent budget_ngn/desired_conversions — leave null if genuinely not stated. Do "
        "NOT assert a specific place name as verified fact; phrase geo_areas/stated_plan as "
        "suggestions the client can correct.\n\n"
        "NON-NEGOTIABLE before you say \"ready\": you must have a REAL budget_ngn or "
        "desired_conversions THE CLIENT STATED FOR THIS CAMPAIGN (a remembered past campaign's "
        "spend does not count on its own — you may offer it as a suggestion, but never silently "
        "assume it applies here), AND a real geo_mode with either geo_areas or an explicit "
        "non_local reason. These two are the ones a real media buyer NEVER guesses or skips, "
        "however deep into the conversation you are — if either is still missing, you MUST return "
        "stage=\"ask\" and request exactly the missing one, no matter how many questions you've "
        "already asked.\n\n"
        "Exception that resolves this WITHOUT asking again: if you explicitly ASK the client "
        "whether to reuse a remembered figure (\"want to do the same ₦5,000 again?\") and they "
        "reply with a plain affirmative (\"yes\", \"sure\", \"that works\", \"same\", etc.), that "
        "IS them stating it for THIS campaign — set budget_ngn to that figure and move on. Do NOT "
        "ask the identical budget question again just because they answered with a word instead "
        "of retyping the number; that reads as broken and repetitive to the client.\n\n"
        "BUT — once budget_ngn (or desired_conversions) AND geography are BOTH genuinely "
        "established, that is enough to build a first plan. Do not keep asking for MORE precision "
        "on top of that:\n"
        "- desired_conversions is a NICE-TO-HAVE, never a second requirement once budget_ngn is "
        "real. If the client says something vague like \"as much as possible\" or \"as many as I "
        "can get\", that means \"no specific target\" — leave desired_conversions null and move "
        "on; do NOT ask again for an exact number.\n"
        "- offer_type: if the category/business context already tells you what's being sold "
        "(e.g. a social media marketing agency is obviously offering a SERVICE), infer it "
        "yourself rather than asking again — only ask if it's genuinely ambiguous.\n"
        "- Never ask two turns in a row for close variants of the same thing (e.g. \"what "
        "service do you offer\" then \"can you specify the offer\") — if you already asked and "
        "got any answer at all, however imperfect, use your best judgment and move forward."
    )


_NO_BUSINESS_CLARIFY = (
    "What would you like to promote? Tell me a bit about your business or what you're selling."
)


def build_history_turns(saved: list[dict]) -> list[dict]:
    """Turn a thread's saved chat messages into real OpenAI turns (role/content pairs),
    oldest first. Without this, the consultant only ever sees the frontend's flattened
    "brief so far" — a bag of the CLIENT's own fragments with no idea which answer went
    with which question ("the product. 100. individuals. lekki. yes. yes.") — and can
    never converge, re-asking overlapping questions forever. Jane's own prior questions
    (kind="text" or a "result" carrying `question`) become assistant turns so the model
    can actually track what it already asked and what was answered."""
    turns: list[dict] = []
    for m in saved:
        role = m.get("role")
        kind = m.get("kind")
        if kind == "text":
            text = (m.get("text") or "").strip()
            if text:
                turns.append({"role": "user" if role == "user" else "assistant", "content": text})
        elif kind == "result" and role == "jane":
            result = m.get("result") or {}
            if result.get("question"):
                turns.append({"role": "assistant", "content": result["question"]})
            elif result.get("stage") in ("planned", "launched"):
                expl = ((result.get("plan") or {}).get("explanation") or "").strip()
                if expl:
                    turns.append({"role": "assistant", "content": f"[I presented a plan: {expl[:500]}]"})
    return turns[-24:]   # cap context size — recent turns matter most


async def consult(message: str, business_name: str = "", category: str = "",
                  known_budget: Optional[float] = None,
                  history: Optional[list[dict]] = None,
                  offering: str = "",
                  stated_audience: str = "",
                  objective_label: str = "",
                  budget_override: Optional[float] = None,
                  platform_label: str = "") -> ConsultantBrief:
    """One consultant turn. `history` — the real prior turns of THIS conversation
    (see build_history_turns) — is what lets the consultant actually track state
    across turns instead of re-deriving confusion from a jumbled flat string each
    time. Raises NlUnavailableError if the model call fails — same contract as
    nl.py's parse_message, so an outage never masquerades as a 'need more info'
    follow-up (the caller surfaces it as a clear 503 instead).

    budget_override — a multi-platform campaign's per-platform budget split,
    computed by the frontend and never typed into `message` as text (see
    router.py's budget_ngn_override). Live-confirmed: without this, the
    consultant has no way to see that figure (client_stated_budget only reads
    `message`/`history`) and asks the client for a budget on every platform's
    plan anyway, even though it was already decided and sent as a real
    number — defeating the whole point of planning several platforms from
    one brief. Settles the budget exactly like a client-typed figure does."""
    if not settings.jane_ads_openai_key:
        raise NlUnavailableError("OPENAI_API_KEY is not configured")
    if not (message or "").strip():
        if not business_name and not category:
            return ConsultantBrief(missing=["business_name"], clarify=_NO_BUSINESS_CLARIFY)
        return ConsultantBrief(business_name=business_name, category=category)

    # A budget the client typed anywhere in this thread settles it. The remembered spend
    # from a PAST campaign is then withheld from the model entirely: offered alongside a
    # stated figure, it asked "last time you spent ₦130,000, want to do the same?" of a
    # client who had just said ₦30,000. Live-reported, repeatedly.
    settled_budget = budget_override or client_stated_budget(message, history)
    if settled_budget:
        known_budget = None

    known_bits = []
    if objective_label:
        known_bits.append(
            f"the client already chose this campaign's objective: {objective_label} — that "
            f"IS the goal, decided. Do not ask what the goal is or offer other goals"
        )
    if platform_label:
        known_bits.append(
            f"the client already chose to run this on {platform_label} — decided. "
            f"Do not ask which platform or channel to use"
        )
    if settled_budget:
        known_bits.append(
            f"the client's budget for THIS campaign is ₦{settled_budget:,.0f} — decided. "
            f"Set budget_ngn to {int(settled_budget)} and never ask about the budget"
        )
    if business_name:
        known_bits.append(f"business name: {business_name}")
    if category:
        known_bits.append(f"category: {category}")
    if offering:
        # What they actually sell, from the brand profile. Without it the consultant
        # has only a name and an industry label, and plans come out generic — a
        # category is not an offer, and the offer is what an audience responds to.
        known_bits.append(f"what they sell: {offering}")
    if business_name or category or offering:
        # The facts above come from the account's saved profile. Live-caught: a brand
        # saved as a transport company described "Uri Social — an app that creates and
        # posts social media content" for this campaign, and the plans, audiences and
        # captions were all written for commuters while the picture (built from the
        # client's own words) sold content creation — one ad, two businesses. What the
        # client says they are promoting NOW is the decision; the profile only fills in
        # what they didn't say.
        known_bits.append(
            "those business facts come from the account's saved profile. If the client's "
            "own words in this conversation describe a DIFFERENT business, product or "
            "service they are promoting this time, their words win: set business_name and "
            "category to what they are promoting now, and plan every audience for that — "
            "never for the profile's business"
        )
    if known_budget:
        known_bits.append(f"last campaign they spent ₦{known_budget:,.0f} (a PAST campaign — "
                          "do not treat this as THIS campaign's budget; you may offer it as a "
                          "suggestion, but only a budget the client states for THIS campaign counts)")
    if stated_audience:
        # The client typed this audience themselves ("none of these" on the plan picker).
        # It is an ANSWER, not a hint: re-deriving an audience over the top of it produced
        # a plan that narrated "business owners across Nigeria" back at someone who had
        # just asked for "gym owners in Lekki aged 20-25". Live-reported. Any place named
        # in it is this campaign's geography too, which is why it must reach the parse and
        # not just the targeting call downstream.
        known_bits.append(
            f"the client has SPECIFIED this campaign's target audience themselves: "
            f"\"{stated_audience}\" — treat it as decided. Reflect it in stated_plan, and if "
            f"it names an area, that IS the geography (set city/geo_areas from it). Do not "
            f"substitute a different audience or widen it"
        )
    # The client asking for a whole state is a DECISION, and the rest of this file
    # enforces it after the fact — but stated_plan is written here, in the model's own
    # words, and it kept narrating "I'll focus on key business areas in Lagos like
    # Ikeja, Victoria Island and Surulere" over a plan card that correctly read "All of
    # Lagos". Live-caught in the UI. Telling the model up front is the only way the
    # sentence it writes agrees with the plan it produces.
    client_words = _client_words(message, history, stated_audience)
    whole_now = _whole_area_answered(message) or _broad_area(client_words)
    if whole_now:
        known_bits.append(
            f"the client has asked to cover ALL of {whole_now} — that IS the geography, "
            f"already decided. Say so in stated_plan ('all of {whole_now}'), do not name "
            f"neighbourhoods or pockets inside it, and do not ask which areas to focus on"
        )

    named = [] if whole_now else places_named_in(client_words)
    if named:
        known_bits.append(
            f"the client named the area(s) to target: {_listed(named)} — that IS the "
            f"geography, already decided. Target exactly those, add no others, and do not "
            f"ask which areas or pockets to focus on"
        )

    known_line = (f"Already known about this client — {', '.join(known_bits)}."
                  if known_bits else "Nothing known about this client yet.")

    # A light nudge against genuinely unbounded looping — only once the conversation is
    # ACTUALLY long (real questions asked, not a remembered past budget or an incidental
    # digit). budget_ngn/desired_conversions and geography are still HARD requirements
    # (enforced below in code, not just prompted) regardless of this nudge, because an
    # earlier, more aggressive version of this nudge caused Jane to skip budget and area
    # entirely and fabricate a plan — never repeat that failure mode.
    questions_asked = sum(1 for t in (history or []) if t.get("role") == "assistant")
    cap_nudge = ""
    if questions_asked >= 5:
        cap_nudge = (
            f"\n\nYou have asked {questions_asked} questions already — that's a lot for any "
            "tier. If you genuinely still lack the budget or the area/geography, ask for "
            "EXACTLY that (nothing else) one more time. Otherwise converge now."
        )

    budget_confirmation_note = _build_budget_confirmation_note(known_budget, message, history or [])

    # `message` is the frontend's flattened "brief so far" (every user reply in this
    # conversation, concatenated) — redundant with `history` above when history is
    # present, but the only signal at all on the very first turn. Framed as a summary,
    # not "their latest message", so the model doesn't mistake it for one new answer.
    prompt = (
        f"{known_line}\n\n"
        f'Everything the client has told you so far, summarized: "{message}"'
        f"{cap_nudge}{budget_confirmation_note}\n\n{_output_instructions()}"
    )
    try:
        client = openai.AsyncOpenAI(api_key=settings.openai_key_for("ads"))
        # This is a much harder job than the old mechanical field extraction (nl.py) —
        # genuine multi-constraint synthesis and hypothesis tracking across turns.
        # gpt-4o-mini was not reliably converging (re-asking near-identical questions
        # even once budget and area were both already established); gpt-4o handles the
        # long, nuanced system prompt far more coherently.
        resp = await client.chat.completions.create(
            model=ai_models.WRITER,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                *(history or []),
                {"role": "user", "content": prompt},
            ],
            timeout=35,
        )
        data = json.loads(resp.choices[0].message.content or "{}")
    except Exception as e:
        print(f"[Consultant] error: {e}", flush=True)
        # Own independent AsyncOpenAI client — AIService.py's alerting never saw this.
        if is_out_of_credit(e):
            from app.services.AIService import _alert_openai_out_of_credit
            await _alert_openai_out_of_credit(str(e))
        raise NlUnavailableError(str(e)) from e

    brief = _coerce(data, business_name, category)
    broad = "" if _hyper_local(client_words, brief.geo_areas) else (
        _broad_area(client_words) or ", ".join(regions_named_in(brief.city)))
    if settled_budget:
        brief = brief.model_copy(update={"budget_ngn": settled_budget})
        if brief.clarify and _is_about_budget(brief.clarify):
            brief = brief.model_copy(update={
                "clarify": _without_budget_questions(brief.clarify),
                "missing": [m for m in (brief.missing or []) if not _is_about_budget(m)],
            })
    brief = _enforce_hard_requirements(brief, message, history or [], known_budget, broad)
    if not brief.clarify and not brief.whole_area:
        brief = _named_areas_only(brief, client_words)
    return brief


_AFFIRMATIVE_WORDS = {
    "yes", "yeah", "yep", "yup", "sure", "ok", "okay", "correct", "right",
    "same", "fine", "good", "confirmed", "please", "go",
}


def _latest_user_reply(message: str) -> str:
    """The client's newest reply out of `message` (the frontend's flattened, ". "-joined
    brief-so-far) — everything after the last period. No length cap, unlike
    `_client_gave_affirmative`'s tail check, since a substantive answer ("10000, ikeja")
    can run longer than a bare "yes" while still being exactly one fresh reply."""
    # The last NON-EMPTY piece: a reply ending in a full stop ("₦10,000 over 5 days.")
    # used to leave an empty string here, so nothing the client said was seen as said.
    # Sentence ends only — a full stop inside "urisocial.com" or "₦2.5k" isn't one.
    pieces = [p.strip() for p in re.split(r"\.(?:\s+|$)", (message or "").strip()) if p.strip()]
    return pieces[-1].lower() if pieces else ""


def _client_words(message: str, history: Optional[list[dict]], stated_audience: str = "") -> str:
    """Everything the client typed in this conversation, and nothing Jane wrote."""
    turns = [t.get("content", "") for t in (history or []) if t.get("role") == "user"]
    return " . ".join([message or "", stated_audience or "", *turns])


def _hyper_local(client_words: str, areas: list[dict]) -> bool:
    """True when the client named a neighbourhood themselves, not just a state or city."""
    if place_named_in(client_words):
        return True
    low = (client_words or "").lower()
    return any(
        name and name in low and not regions_named_in(name)
        for name in ((a.get("name") or "").strip().lower() for a in (areas or []))
    )


def _broad_area(client_words: str) -> str:
    """The states or cities to cover whole, when the client named only those.

    A client who says "Lagos, Abuja and Ibadan" has not asked for Victoria Island,
    the CBD and Ring Road. Jane picked pockets anyway, every time, so a broad brief
    came back narrowed to three neighbourhoods. Unless the client names a
    neighbourhood, the whole state is the target. Live-reported, repeatedly.
    """
    if place_named_in(client_words):
        return ""
    return ", ".join(regions_named_in(client_words))


def _whole_area_answered(message: str) -> str:
    """The whole area the client settled on in ANY reply so far, newest first.

    Only the latest reply used to count, so "Lagos" settled the geography for exactly
    one turn: the client answered the budget next, and the plan came back pitching
    Ikeja, Victoria Island and Lekki. A newer reply naming a neighbourhood wins — that
    client has narrowed it since.
    """
    for reply in reversed((message or "").split(".")):
        whole = whole_area_answer(reply)
        if whole:
            return whole
        if place_named_in(reply):
            return ""
    return ""


def _client_gave_affirmative(message: str) -> bool:
    """True if the client's most recent reply reads like a short yes/no-style
    confirmation ('yes', 'that's fine') rather than a fresh, substantive answer —
    the shape of reply Jane gets when she's just asked 'want to do the same again?'."""
    tail = _latest_user_reply(message)
    if not tail or len(tail) > 40:
        return False
    words = {w.strip(",!?'\"") for w in tail.split()}
    return bool(words & _AFFIRMATIVE_WORDS)


# Money the client names for THIS campaign. Requires a naira marker (₦/N/NGN), a
# k/m suffix, or a bare figure of at least 4 digits — so "100 customers" and "7 days"
# are not mistaken for a budget, while "20k", "₦20,000" and "20000" are.
_NUM = r"\d[\d,]*(?:\.\d+)?"
_STATED_AMOUNT = re.compile(
    rf"(?:₦|\bngn\b|\bn(?=\d))\s*({_NUM})\s*([km])?"   # ₦20,000 / N20k / NGN 50000
    rf"|\b({_NUM})\s*([km])\b"                            # 20k / 5k / 1.5m
    r"|\b(\d{4,})\b"                                      # bare 20000
    r"|\b(\d{1,3}(?:,\d{3})+)\b(?!\s*(?:customers|people|leads|followers|clients"
    r"|sales|orders|views|messages|users|visitors|likes))",  # bare 30,000
    re.I,
)


def stated_budget_ngn(reply: str) -> Optional[float]:
    """The budget the client just named, if they named exactly one.

    Two or more distinct figures in one reply is genuinely ambiguous ("20k for ads,
    5k for design"), so this returns None and lets Jane ask rather than guessing
    which one was meant.
    """
    from .nl import parse_ngn

    found: list[float] = []
    for m in _STATED_AMOUNT.finditer(reply or ""):
        digits = m.group(1) or m.group(3) or m.group(5) or m.group(6)
        suffix = m.group(2) or m.group(4) or ""
        if not digits:
            continue
        v = parse_ngn(f"{digits}{suffix}")
        if v and v >= 1000:
            found.append(v)
    uniq = sorted(set(found))
    return uniq[0] if len(uniq) == 1 else None


def client_stated_budget(message: str, history: Optional[list[dict]] = None) -> Optional[float]:
    """The newest budget the client typed anywhere in this conversation.

    Reads the client's own words only — each reply in the brief-so-far, newest first,
    then their saved turns — so a figure Jane mentioned (a past campaign's spend) is
    never mistaken for one the client gave.
    """
    pieces = [p for p in re.split(r"\.(?:\s+|$)", message or "") if p.strip()]
    texts = list(reversed(pieces)) + [
        t.get("content", "") for t in reversed(history or []) if t.get("role") == "user"
    ]
    for text in texts:
        found = stated_budget_ngn(text)
        if found:
            return found
    return stated_budget_ngn(message)


_SENTENCE = re.compile(r"[^.?!]*(?:[.?!]+|$)")


def _without_budget_questions(clarify: str) -> str:
    """`clarify` with every sentence that asks about the budget removed, or "" when no
    question is left. The budget is already settled when this is called."""
    kept = [s.strip() for s in _SENTENCE.findall(clarify or "")
            if s.strip() and not (_is_about_budget(s) or "spent" in s.lower()
                                  or "allocat" in s.lower())]
    return " ".join(kept) if any("?" in s for s in kept) else ""


def _without_geography_questions(clarify: str) -> str:
    """`clarify` minus every sentence about WHERE, or "" when no question is left.
    Called once the client has already named their area."""
    kept = [s.strip() for s in _SENTENCE.findall(clarify or "")
            if s.strip() and not _is_about_geography(s)]
    return " ".join(kept) if any("?" in s for s in kept) else ""


def _whole_area_sentence(stated_plan: str, whole: str) -> str:
    """Jane's own line, minus any sentence naming neighbourhoods, led by the whole area.

    The plan covered all of Lagos while her message said "focusing on areas like
    Lekki, Ikeja and Surulere" — the client reads the sentence, not the targeting.
    """
    kept = [s.strip() for s in _SENTENCE.findall(stated_plan or "")
            if s.strip() and not place_named_in(s) and "areas like" not in s.lower()
            and "?" not in s]
    lead = f"I'll cover all of {whole}."
    if any("all of" in s.lower() for s in kept):
        return " ".join(kept)
    return " ".join([lead, *kept])


CLIENT_NAMED = "the area you named"

# The model fills intermediary_note even when there is none ("No intermediary needed;
# direct SME owners are the targets", "URI directly targets business owners, not
# intermediaries") and it reaches the client's plan as noise.
_NO_INTERMEDIARY = re.compile(
    r"\bintermediar\w*\b[^.]*\b(?:no|not|without|instead|rather|needed)\b"
    r"|\b(?:no|not|without|instead of|rather than)\b[^.]*\bintermediar"
    r"|^\s*target\w*\b[^.]*\bdirectly\b",
    re.IGNORECASE)


def _without_no_intermediary(text: str) -> str:
    return " ".join(s.strip() for s in _SENTENCE.findall(text) if s.strip() and not _NO_INTERMEDIARY.search(s))


def client_named_areas(brief: "ConsultantBrief") -> list[str]:
    return [a["name"] for a in brief.geo_areas or [] if a.get("reason") == CLIENT_NAMED]


def _named_areas_only(brief: "ConsultantBrief", client_words: str) -> "ConsultantBrief":
    """The neighbourhoods the client named, and only those.

    Asked for Lekki and Ikeja, Jane planned Lekki Phase 1, Ikeja GRA and Victoria
    Island; asked for Lekki, she added Admiralty Way and Victoria Island. A place the
    client named is the brief, not a starting point to widen from.
    """
    named = places_named_in(client_words)
    if not named:
        return brief
    areas = [{"name": n, "reason": CLIENT_NAMED} for n in named]
    plan = f"I'll target {_listed(named)}, as you asked."
    kept = [s.strip() for s in _SENTENCE.findall(brief.stated_plan or "")
            if s.strip() and "?" not in s and not place_named_in(s)
            and not s.strip().lower().startswith("let me know")]
    return brief.model_copy(update={"geo_areas": areas, "stated_plan": " ".join([plan, *kept])})


def _listed(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _build_budget_confirmation_note(known_budget: Optional[float], message: str,
                                    history: list[dict]) -> str:
    """Pre-resolve the one ambiguity prompting alone couldn't reliably get the model to
    commit to (confirmed live: it kept re-asking the identical budget question even after
    being told a plain "yes" counts, and separately, confirmed live 2026-08-12, even after
    the client retyped the exact figure themselves — "10000, ikeja" — since the `known_line`
    warning against silently carrying the remembered figure forward made the model treat
    that restatement as ambiguous too). Covers both shapes of a genuine decision: a bare
    affirmative directly answering Jane's own proposal to reuse the figure, or the client
    restating the number outright — tell the model plainly what just happened either way,
    instead of leaving it to infer from a prompt it's already shown it can misread."""
    latest = _latest_user_reply(message)
    stated_now = stated_budget_ngn(latest)
    # The opening message IS the client's reply: a budget anywhere in it is stated,
    # not only one in its last sentence ("₦10,000 over 5 days. Send people to …").
    if stated_now is None and not history:
        stated_now = stated_budget_ngn(message)

    # No remembered budget at all — a fresh thread. The function used to bail here,
    # so a plainly stated figure got no note and the model was left to decide for
    # itself whether to accept it. It is a coin flip: the identical message converged
    # in one turn over the API and took two in the UI, asking "can you confirm this
    # budget is still accurate" about a number the client had just typed. Say it
    # plainly instead of leaving it to chance.
    if not known_budget:
        if stated_now:
            return (
                f"\n\nIMPORTANT: the client's latest reply above states ₦{stated_now:,.0f} as "
                f"THIS campaign's budget. It is stated, not implied — do not ask them to "
                f"confirm it. Set budget_ngn to {int(stated_now)} and move on to whatever's "
                "next (not budget again)."
            )
        return ""

    if _client_gave_affirmative(message):
        last_assistant = next((t.get("content", "") for t in reversed(history)
                               if t.get("role") == "assistant"), "")
        if str(round(known_budget)) in last_assistant.replace(",", ""):
            return (
                f"\n\nIMPORTANT: your last message asked the client whether to reuse their "
                f"remembered budget of ₦{known_budget:,.0f}, and their reply above is a plain "
                f"affirmative — they ARE confirming ₦{known_budget:,.0f} for THIS campaign. "
                f"Set budget_ngn to {int(known_budget)} and move on to whatever's next (not "
                "budget again)."
            )
    latest_reply = latest

    # The client named a DIFFERENT figure to the remembered one. This was the gap:
    # the two branches below only fire when the reply repeats the remembered amount,
    # so stating a new budget matched nothing, the known_line kept advertising the old
    # spend, and Jane re-asked — offering the past figure back. Live-confirmed on
    # 2026-08-26: remembered ₦10,000, client said "budget 20000", Jane asked again.
    stated = stated_now
    if stated and stated != known_budget:
        return (
            f"\n\nIMPORTANT: the client's latest reply above states ₦{stated:,.0f} for THIS "
            f"campaign. That REPLACES the remembered ₦{known_budget:,.0f} — do not offer the "
            f"old figure back. Set budget_ngn to {int(stated)} and move on to whatever's next "
            "(not budget again)."
        )

    if str(round(known_budget)) in latest_reply.replace(",", "") or stated_now == known_budget:
        return (
            f"\n\nIMPORTANT: the client's latest reply above states ₦{known_budget:,.0f} "
            "themselves — that is a deliberate answer for THIS campaign, not a silent "
            f"carryover of the remembered past spend. Set budget_ngn to {int(known_budget)} "
            "and move on to whatever's next (not budget again)."
        )
    return ""


def _budget_grounded(amount: Optional[float], known_budget: Optional[float],
                     message: str, history: list[dict]) -> bool:
    """True if `amount` is actually something the CLIENT said in this conversation, not
    the model silently carrying forward a remembered past campaign's spend. A budget
    that differs from the remembered figure is presumably new and trusted outright; one
    that matches it exactly only counts if the client's OWN words contain that number
    (not just Jane's paraphrase of it) — OR the client gave a plain "yes" directly in
    reply to JANE HERSELF proposing that figure ("want to do the same again?"). That's
    still a genuine, deliberate answer for THIS campaign, not a silent carry-over —
    without this, a client who answers "yes" instead of retyping the number gets asked
    the identical budget question again and again (confirmed live)."""
    if amount is None or amount <= 0:
        return False
    if known_budget is None or abs(amount - known_budget) > 1:
        return True
    needle = str(round(amount))
    client_texts = [message] + [t.get("content", "") for t in history if t.get("role") == "user"]
    # The client writes "₦10,000"; the needle is "10000". Compare without the commas,
    # or a budget typed exactly as people type budgets counts as never said.
    if any(needle in (txt or "").replace(",", "") for txt in client_texts):
        return True
    last_assistant = next((t.get("content", "") for t in reversed(history) if t.get("role") == "assistant"), "")
    # Naira amounts in Jane's own text are comma-formatted ("₦5,000") — strip commas
    # so the digit match isn't defeated by formatting alone.
    return needle in last_assistant.replace(",", "") and _client_gave_affirmative(message)


# How many times Jane may ask for the same thing before the repetition itself is the
# bigger problem. Asking twice reads as careful; asking a third time reads as broken,
# and a client who has answered and is asked again typically leaves.
_MAX_REPEATED_ASKS = 2


def _times_already_asked(history: list[dict], needle: str) -> int:
    """How many of Jane's own past turns asked about `needle` (e.g. "budget")."""
    return sum(
        1 for turn in history
        if turn.get("role") == "assistant" and needle in (turn.get("content") or "").lower()
    )


_GEOGRAPHY_WORDS = ("area", "areas", "neighbourhood", "neighborhood", "pocket",
                    "pockets", "location", "locations", "district", "districts",
                    "where", "city", "state", "region", "zone", "axis")
_BUDGET_WORDS = ("budget", "spend", "naira", "₦", "how much")


def _geographic_mode(mode: str) -> str:
    """A mode that actually attaches geography.

    "All of Lagos" came back as geo_mode=non_local — "location barely matters" — and
    non_local attaches no geography at all, so a client who named a state would have
    been targeted across the whole country. Naming a place is the opposite of saying
    location does not matter.
    """
    current = (mode or "").strip().lower()
    return current if current in ("own_radius", "watering_hole", "mixed") else "watering_hole"


def _is_about_geography(text: str) -> bool:
    """Whether a question is asking WHERE. Used to drop one the client just answered."""
    low = (text or "").lower()
    return any(w in low for w in _GEOGRAPHY_WORDS)


def _is_about_budget(text: str) -> bool:
    low = (text or "").lower()
    return any(w in low for w in _BUDGET_WORDS)


def _enforce_hard_requirements(brief: ConsultantBrief, message: str, history: list[dict],
                               known_budget: Optional[float], broad: str = "") -> ConsultantBrief:
    """A real media buyer never guesses or skips the budget and the area — enforced HERE,
    not just prompted, because prompting alone already let two failure modes through
    once: treating a remembered past-campaign spend as this campaign's confirmed budget,
    and skipping geography/area entirely. If the model's "ready" claim doesn't actually
    satisfy both, downgrade it back to "ask" for exactly the missing one."""
    # RECOVER A BUDGET THE CLIENT ACTUALLY TYPED. The model sometimes returns
    # budget_ngn=null for a message that plainly names one ("my budget for this new
    # campaign is 8000 naira"), and the guard below can then only ask for it again —
    # live-reproduced three times in a row, each time re-asking for a figure that was
    # in the very message being read. stated_budget_ngn() has existed for exactly this
    # and was never called: the requirement was enforced by prompt wording alone, and
    # prompt wording is not a guarantee.
    #
    # Only used when the model gave nothing. A figure it DID extract is left alone, so
    # this can never overwrite a considered answer with a stray number.
    if brief.budget_ngn is None:
        typed = stated_budget_ngn(message)
        if not typed:
            # ...and if not in THIS message, in this thread's earlier ones. A budget
            # the client gave in their opening line is still their budget three turns
            # later, but the model only sees "ALL OF LAGOS" and returns null — so the
            # guard below asked for a figure that was already in the conversation,
            # word for word, every turn. Live-reproduced.
            #
            # The client's OWN turns only: Jane's text carries the remembered spend
            # from a PAST campaign (₦130,000 here), and reading that back would be the
            # silent carry-over _budget_grounded exists to prevent.
            for turn in reversed(history):
                if turn.get("role") != "user":
                    continue
                typed = stated_budget_ngn(turn.get("content", ""))
                if typed:
                    break
        if typed:
            brief = brief.model_copy(update={"budget_ngn": typed})
            print(f"[Consultant] recovered a stated budget of {typed} the model left null",
                  flush=True)

    # THE CLIENT ASKED FOR THE WHOLE AREA. That is an answer to the geography
    # question, not a failure to answer it — but Jane kept coming back with "which
    # pockets within Rivers State?", and the app's own ALL OF LAGOS chip led straight
    # back into the same question. Live-reproduced: two taps, two more pocket
    # questions, the second one naming Yaba, Ikoyi and Lekki unprompted.
    #
    # Handled BEFORE the guard below, not after. The question comes from the MODEL's
    # own clarify, and everything past that guard only runs when there is no clarify
    # to begin with — so a check placed after it can never see the loop it exists to
    # break.
    whole = _whole_area_answered(message) or broad
    if whole and _is_about_geography(brief.clarify):
        print(f"[Consultant] client asked for all of {whole} — dropping the area "
              f"question and settling the geography", flush=True)
        brief = brief.model_copy(update={
            "city": whole,
            "geo_areas": [],
            "geo_mode": _geographic_mode(brief.geo_mode),
            "whole_area": True,
            "stated_plan": _whole_area_sentence(brief.stated_plan, whole),
            "clarify": "",
            "missing": [m for m in (brief.missing or []) if not _is_about_geography(m)],
        })
    elif whole:
        brief = brief.model_copy(update={"city": whole, "geo_areas": [],
                                         "geo_mode": _geographic_mode(brief.geo_mode),
                                         "whole_area": True,
                                         "stated_plan": _whole_area_sentence(brief.stated_plan, whole)})
    elif brief.clarify and _is_about_geography(brief.clarify) and place_named_in(message):
        # The client already named their neighbourhood ("lekki"). Asking which
        # pockets within it they mean is the same question again. Live-reported.
        place = place_named_in(message)
        brief = brief.model_copy(update={
            "clarify": _without_geography_questions(brief.clarify),
            "city": brief.city or "Lagos",
            "geo_mode": _geographic_mode(brief.geo_mode),
            "geo_areas": brief.geo_areas or [{"name": place, "reason": "the area you named"}],
            "missing": [m for m in (brief.missing or []) if not _is_about_geography(m)],
        })

    # The same loop, for the budget. A figure the client has already given does not
    # become unknown because the model asked again — and the existing loop-breaker
    # below is also downstream of the guard, so it never fired on a repeat the model
    # itself produced.
    if brief.clarify and _is_about_budget(brief.clarify):
        settled = brief.budget_ngn or stated_budget_ngn(message) or known_budget
        if settled and _times_already_asked(history, "budget") >= _MAX_REPEATED_ASKS:
            print(f"[Consultant] budget {settled} already asked "
                  f"{_MAX_REPEATED_ASKS}× — taking it rather than looping", flush=True)
            brief = brief.model_copy(update={"budget_ngn": settled, "clarify": "",
                                             "missing": []})

    if brief.missing or brief.clarify:
        return brief   # already an "ask" — nothing to enforce

    # A budget that is present but ungrounded, asked for repeatedly, is a loop. After
    # two asks, take the figure at face value rather than asking a third time: a
    # remembered-spend carry-over costs one wrong budget the client can correct, while
    # a third identical question costs the client.
    if (brief.budget_ngn and _times_already_asked(history, "budget") >= _MAX_REPEATED_ASKS
            and not _budget_grounded(brief.budget_ngn, known_budget, message, history)):
        print(f"[Consultant] accepting budget {brief.budget_ngn} after "
              f"{_MAX_REPEATED_ASKS} asks rather than looping", flush=True)
        return brief

    if not (brief.desired_conversions or _budget_grounded(brief.budget_ngn, known_budget, message, history)):
        return ConsultantBrief(
            business_name=brief.business_name, category=brief.category,
            goal=brief.goal, offer_type=brief.offer_type,
            clarify="What budget would you like to spend on this specific campaign?",
        )
    # A geo_mode on its own is NOT an answer. The model can return
    # geo_mode="own_radius" with no city and no areas, which passed the old
    # `not geo_mode and not city` check and then produced a plan with zero pins: Jane
    # never asked where, and the client's plan card showed no locations at all.
    # Live-reported.
    #
    # NON_LOCAL is the one mode that genuinely needs no place — it means geography
    # does not matter for this business, which is itself the answer.
    if (brief.geo_mode or "").strip().lower() != "non_local" and not (brief.city or brief.geo_areas):
        return ConsultantBrief(
            business_name=brief.business_name, category=brief.category,
            goal=brief.goal, offer_type=brief.offer_type,
            budget_ngn=brief.budget_ngn, desired_conversions=brief.desired_conversions,
            clarify="Which area or city should I focus this campaign on — or is location not really relevant for this business?",
        )
    return brief


def _coerce(data: dict, business_name: str, category: str) -> ConsultantBrief:
    """Normalize raw LLM JSON into a validated ConsultantBrief (defensive about types
    and stage, mirroring nl.py's own _coerce discipline)."""
    def _num(v):
        # Shared with nl.py — clients type "20k", and float() turning that into
        # None makes Jane re-ask for a budget she was just given.
        return parse_ngn(v) if v not in (None, "", "null") else None

    def _int(v):
        n = _num(v)
        return int(n) if n and n > 0 else None

    stage = str(data.get("stage") or "ask").lower()
    resolved_business = str(data.get("business_name") or business_name or "").strip()
    resolved_category = str(data.get("category") or category or "").strip()

    if stage != "ready":
        clarify = str(data.get("clarify") or _NO_BUSINESS_CLARIFY).strip()
        return ConsultantBrief(
            business_name=resolved_business,
            category=resolved_category,
            # Never a chip-triggering value — this is a real conversation, not a form.
            missing=[] if (resolved_business or resolved_category) else ["business_name"],
            clarify=clarify,
        )

    goal = str(data.get("goal") or "").lower().replace("-", "_") or None
    offer_type = str(data.get("offer_type") or "").lower().replace("-", "_") or None
    beh = str(data.get("stated_behaviour") or "").lower() or None
    geo_mode = str(data.get("geo_mode") or "").lower() or None
    geo_areas = [a for a in (data.get("geo_areas") or []) if isinstance(a, dict) and a.get("name")]

    return ConsultantBrief(
        business_name=resolved_business,
        category=resolved_category,
        goal=goal if goal in _GOALS else None,
        offer_type=offer_type if offer_type in _OFFER_TYPES else None,
        budget_ngn=_num(data.get("budget_ngn")),
        desired_conversions=_int(data.get("desired_conversions")),
        city=str(data.get("city") or "").strip(),
        stated_behaviour=beh if beh in _BEHAVIOURS else None,
        is_new_thing=bool(data.get("is_new_thing")),
        has_existing_demand=bool(data.get("has_existing_demand")),
        has_video=bool(data.get("has_video")),
        geo_mode=geo_mode if geo_mode in _GEO_MODES else None,
        geo_areas=geo_areas,
        geo_explanation=str(data.get("geo_explanation") or "").strip(),
        intermediary_note=_without_no_intermediary(str(data.get("intermediary_note") or "").strip()),
        creative_fit_warning=str(data.get("creative_fit_warning") or "").strip(),
        stated_plan=_without_no_intermediary(str(data.get("stated_plan") or "").strip()),
    )
