"""
Jane + Ads — watering-hole / pin-and-pocket geo targeting.

Extends the geography layer of the decision logic. The suburb is the container; the
NAMED micro-locations inside it are the real targets. A tight pin concentrates a small
budget on the few thousand people who matter.

Source roles (the whole game — "confidently wrong" is worse than "admits uncertainty"):
  • AI reasoning  → PROPOSE what kind of place fits (judgment). Never trusted for coords.
  • Geocoding     → LOCATE & VALIDATE the pin (real map service). Stops hallucination.
  • Web search    → CHECK freshness when uncertain (not wired here yet).
  • Performance   → the MOAT: which pins actually converted (learned over time).

Golden rule: NEVER pin a location we can't validate. If geocoding can't confirm it,
fall back to a broader known-good area and say so.

Pure orchestration + injectable providers → the static providers make it fully
unit-testable now; the LLM proposer and Google geocoder are the production impls.
"""
from __future__ import annotations
from app.core import ai_models

from app.core.ai_credit import is_out_of_credit
import json
import os
import re
from abc import ABC, abstractmethod
from typing import Optional

import aiohttp
import openai

from app.core.config import settings

from .models import GeoMode, GeoPin, GeoPlan, Goal, PinSource, PurchaseBehaviour

# ── Mode decision (PULL vs GO-FIND) ───────────────────────────────────────────
# Businesses that pull customers to a location default to own-radius; the ones that
# must go find customers where they gather are watering-hole.
_WATERING_HOLE_KEYWORDS = {
    "real", "estate", "realtor", "property", "luxury", "premium", "travel", "tour",
    "b2b", "supplier", "wholesale", "distributor", "gallery", "developer", "broker",
}


# How many pockets one campaign targets. A single pocket is too narrow for Meta to
# deliver against (its own "your audience is very narrow" warning, live-reported on a
# one-pocket ad set), and more than three splits a small Nigerian SME budget so finely
# that no pocket gets enough to learn from. Two or three is the working range.
_MAX_POCKETS = 3


def decide_geo_mode(category: str, description: str = "") -> GeoMode:
    text = f"{category} {description}".lower()
    words = set(text.replace(",", " ").replace("/", " ").split())
    if words & _WATERING_HOLE_KEYWORDS:
        return GeoMode.WATERING_HOLE
    return GeoMode.OWN_RADIUS


# ── Geocoding (LOCATE & VALIDATE) ─────────────────────────────────────────────

class Geocoder(ABC):
    @abstractmethod
    async def geocode(self, place: str, city: str) -> Optional[tuple[float, float, float]]:
        """Return (lat, lng, radius_km) for a real place, or None if it can't be
        confirmed. None is the signal that stops an imaginary pin."""
        ...


# A seed of real Lagos micro-locations (the offline moat + test double). radius_km is
# tuned per place: small self-contained estates get tight radii; commercial axes a bit
# wider to respect the ~1km platform minimum.
_LAGOS_PLACES: dict[str, tuple[float, float, float]] = {
    "banana island":        (6.4269, 3.4460, 1.5),
    "dolphin estate":       (6.4780, 3.4020, 1.5),
    "bode thomas":          (6.4990, 3.3620, 1.5),
    "adeniran ogunsanya":   (6.4930, 3.3560, 1.5),
    "victoria island":      (6.4281, 3.4219, 3.0),
    "vi":                   (6.4281, 3.4219, 3.0),
    "ikoyi":                (6.4520, 3.4340, 2.5),
    "lekki":                (6.4470, 3.4700, 3.0),
    "lekki phase 1":        (6.4440, 3.4780, 2.0),
    "admiralty way":        (6.4430, 3.4770, 1.5),
    "surulere":             (6.4990, 3.3540, 3.0),
    "ikeja":                (6.6018, 3.3515, 3.0),
    "computer village":     (6.5960, 3.3420, 1.5),
    "yaba":                 (6.5150, 3.3710, 2.5),
    "oshodi":               (6.5550, 3.3480, 2.5),
    "gbagada":              (6.5450, 3.3900, 2.5),
    "maryland":             (6.5710, 3.3670, 2.0),
}


class StaticGeocoder(Geocoder):
    """Offline geocoder over a curated Lagos gazetteer. Serves tests AND acts as the
    real fallback when no Google key is configured — it still knows the major pockets."""

    def __init__(self, places: Optional[dict[str, tuple[float, float, float]]] = None) -> None:
        self._places = {k.lower(): v for k, v in (places or _LAGOS_PLACES).items()}

    async def geocode(self, place: str, city: str) -> Optional[tuple[float, float, float]]:
        key = place.strip().lower()
        if key in self._places:
            return self._places[key]
        # Loose contains-match so "the Adeniran Ogunsanya axis" still resolves.
        for name, coord in self._places.items():
            if name in key or key in name:
                return coord
        return None


# ── Pin proposal (AI PROPOSES the place) ──────────────────────────────────────

class PinProposer(ABC):
    @abstractmethod
    async def propose(self, business_name: str, category: str, city: str,
                      mode: GeoMode, goal: Goal) -> list[tuple[str, str]]:
        """Return [(place_name, reason), …] — the KIND of pockets that fit. Names only;
        coordinates are the geocoder's job."""
        ...


class StaticPinProposer(PinProposer):
    """Deterministic proposer for tests — returns a fixed list."""

    def __init__(self, proposals: list[tuple[str, str]]) -> None:
        self._proposals = proposals

    async def propose(self, business_name, category, city, mode, goal):
        return list(self._proposals)


class LLMPinProposer(PinProposer):
    """Production proposer — the model PROPOSES named pockets (judgment). It is told to
    name real, well-known places only; the geocoder still validates every one, so an
    invented street is dropped rather than pinned."""

    async def propose(self, business_name, category, city, mode, goal):
        if not settings.jane_ads_openai_key or not city:
            return []
        mode_hint = ("Find the PLACES this kind of customer gathers (offices, estates, "
                     "malls, hubs)." if mode == GeoMode.WATERING_HOLE
                     else "Find the specific commercial streets/pockets in the area where "
                          "buyers actually concentrate (not residential interiors).")
        prompt = (
            f"You are a Lagos media buyer choosing ad targeting for '{business_name}' "
            f"(a {category or 'local business'}) in {city}.\n{mode_hint}\n"
            "Name 2–3 SPECIFIC, REAL, well-known micro-locations (named streets, estates, "
            "or pockets) inside the area — never invent a place; only name ones you are "
            "confident exist. For each give a short reason.\n"
            'Return JSON: {"pins":[{"name":"...","reason":"..."}]}'
        )
        try:
            client = openai.AsyncOpenAI(api_key=settings.openai_key_for("ads"))
            resp = await client.chat.completions.create(
                model=ai_models.SMALL,
                response_format={"type": "json_object"},
                messages=[{"role": "user", "content": prompt}],
                timeout=15,
            )
            data = json.loads(resp.choices[0].message.content or "{}")
            return [(p.get("name", ""), p.get("reason", "")) for p in data.get("pins", []) if p.get("name")]
        except Exception as e:
            print(f"[Geo] LLM proposer error: {e}", flush=True)
            # This proposer's one and only OpenAI call — its own independent
            # AsyncOpenAI client, so AIService.py's alerting never saw it.
            if is_out_of_credit(e):
                from app.services.AIService import _alert_openai_out_of_credit
                await _alert_openai_out_of_credit(str(e))
            return []


class GoogleGeocoder(Geocoder):
    """Production geocoder — validates a named place to real coordinates via the Google
    Geocoding API. Returns None if Google can't confirm it (→ the pin is dropped)."""

    def __init__(self, radius_km: float = 2.0) -> None:
        self._key = os.getenv("GOOGLE_API_KEY", "")
        self._radius_km = radius_km

    async def geocode(self, place: str, city: str) -> Optional[tuple[float, float, float]]:
        if not self._key:
            return None
        address = f"{place}, {city}" if city and city.lower() not in place.lower() else place
        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(
                    "https://maps.googleapis.com/maps/api/geocode/json",
                    params={"address": address, "key": self._key},
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as r:
                    data = await r.json()
            if data.get("status") == "OK" and data.get("results"):
                loc = data["results"][0]["geometry"]["location"]
                return (loc["lat"], loc["lng"], self._radius_km)
        except Exception as e:
            print(f"[Geo] Google geocode error: {e}", flush=True)
        return None


class CompositeGeocoder(Geocoder):
    """Try Google first (freshest), then the Lagos gazetteer. Guarantees major pockets
    resolve even without a Google key, and upgrades precision when the key works."""

    def __init__(self) -> None:
        self._google = GoogleGeocoder()
        self._static = StaticGeocoder()

    async def geocode(self, place: str, city: str) -> Optional[tuple[float, float, float]]:
        return await self._google.geocode(place, city) or await self._static.geocode(place, city)


# Offline fallback knowledge: commercial pockets per area, and wealth pockets for
# watering-hole/luxury. Lets Jane propose real pins even when the LLM is unavailable.
_COMMERCIAL_POCKETS: dict[str, list[tuple[str, str]]] = {
    "surulere": [("Bode Thomas", "commercial street where offices concentrate"),
                 ("Adeniran Ogunsanya", "high foot traffic and offices")],
    "ikeja":    [("Computer Village", "the commercial/tech hub of Ikeja")],
    "victoria island": [("Admiralty Way", "premium retail and corporate strip")],
    "vi":       [("Admiralty Way", "premium retail and corporate strip")],
    "lekki":    [("Admiralty Way", "commercial strip in Lekki Phase 1")],
    "yaba":     [("Yaba", "commercial and student hub")],
}
_WEALTH_POCKETS: list[tuple[str, str]] = [
    ("Banana Island", "where the wealth lives"),
    ("Dolphin Estate", "affluent residential pocket"),
    ("Victoria Island", "where high-value buyers work"),
]


class HeuristicPinProposer(PinProposer):
    """Rule-based proposer over the gazetteer — used when the LLM is unavailable so the
    pin-and-pocket concept still works offline. Every name still passes the geocoder."""

    async def propose(self, business_name, category, city, mode, goal):
        if mode == GeoMode.WATERING_HOLE:
            return list(_WEALTH_POCKETS)
        pockets = _COMMERCIAL_POCKETS.get((city or "").strip().lower())
        if pockets:
            return list(pockets)
        return [(city, "targeting the area broadly")] if city else []


class ChainedPinProposer(PinProposer):
    """Try each proposer until one returns names — LLM first, heuristic as fallback."""

    def __init__(self, *proposers: PinProposer) -> None:
        self._proposers = proposers

    async def propose(self, business_name, category, city, mode, goal):
        for p in self._proposers:
            out = await p.propose(business_name, category, city, mode, goal)
            if out:
                return out
        return []


def default_providers() -> tuple[PinProposer, Geocoder]:
    """Production wiring: LLM proposes (heuristic fallback), Google-then-gazetteer validates."""
    return ChainedPinProposer(LLMPinProposer(), HeuristicPinProposer()), CompositeGeocoder()


_GEO_MODE_MAP = {
    "own_radius": GeoMode.OWN_RADIUS,
    "watering_hole": GeoMode.WATERING_HOLE,
    "mixed": GeoMode.MIXED,
    "non_local": GeoMode.NON_LOCAL,
}


async def geo_plan_from_named_areas(
    mode_str: str, city: str, areas: list[dict], explanation: str = "",
    geocoder: Optional[Geocoder] = None,
) -> Optional[GeoPlan]:
    """Build a GeoPlan directly from the mode + named pockets the CONSULTANT already
    reasoned about (system prompt §7) — skips decide_geo_mode/LLM-proposal entirely,
    just validates what was already decided via real geocoding (still never pins an
    unvalidated place). Returns None for NON_LOCAL — there's no geography to attach
    when it's barely relevant to the business."""
    mode = _GEO_MODE_MAP.get((mode_str or "").strip().lower())
    if mode is None or mode == GeoMode.NON_LOCAL:
        return None

    # "All of Lagos" is a decision, not a gap. Without this the plan still targeted
    # the right place but explained itself with "I couldn't confirm specific pockets"
    # — apologising for doing exactly what the client asked for.
    # A pocket that is itself a whole-area phrase is not a pocket. The variant cards
    # carry "All of Lagos" as their location when the client asked for the whole
    # state, and geocoding that as a neighbourhood finds nothing — which used to
    # degrade into the apologetic "I couldn't confirm specific pockets" fallback.
    named = [a for a in areas if (a.get("name") or "").strip()
             and not whole_area_request(a.get("name") or "")]
    whole = whole_area_request(city) or next(
        (whole_area_request(a.get("name") or "") for a in areas
         if whole_area_request(a.get("name") or "")), "")
    if whole and not named:
        return whole_area_plan(whole, mode)
    areas = named

    geocoder = geocoder or CompositeGeocoder()
    pins: list[GeoPin] = []
    # Three pockets, not four. Client feedback after the first live campaigns: one
    # pocket leaves the audience too narrow for Meta to deliver ("your audience is
    # very narrow"), while four spreads a small budget thin enough that none of them
    # gets a real share. Two or three is the working range, so three is the ceiling.
    for a in areas[:_MAX_POCKETS]:
        name = (a.get("name") or "").strip()
        if not name:
            continue
        coord = await geocoder.geocode(name, city)
        if coord is None:
            continue   # NEVER pin an unvalidated place
        lat, lng, radius_km = coord
        pins.append(GeoPin(name=name, lat=lat, lng=lng, radius_km=radius_km,
                           source=PinSource.GEOCODED, reason=a.get("reason", "")))

    if not pins:
        fallback = city or "the wider area"
        return GeoPlan(
            mode=mode, city=city, pins=[], fallback_area=fallback,
            explanation=explanation or (
                f"I couldn't confirm specific pockets, so I'm targeting {fallback} broadly "
                "rather than guess a location that might not exist."
            ),
        )
    return GeoPlan(mode=mode, city=city, pins=pins, explanation=explanation or _explain(mode, city, pins))


# "All of Lagos", "Ogun as a whole", "statewide" — the client declining pockets.
# A client who says this has answered the geography question; they have not failed to
# answer it. Jane used to keep asking which pockets to focus on, and the chip the app
# offers for exactly this ("ALL OF LAGOS") led straight back into the same question.
_AREA = r"(?P<area>[A-Za-z'.-]+(?:\s+[A-Za-z'.-]+){0,2})"
# Searched for ANYWHERE in the reply, not anchored to the whole string: the client
# types it inside a brief ("promote my tool, budget 20000, all of Lagos") as often as
# they tap it as a chip, and an anchored match silently ignored the former — live-
# caught in the UI, where the brief was honoured for everything except geography.
# The stoplist below, not the anchoring, is what keeps prose out.
_WHOLE_AREA = re.compile(
    r"(?:^|[\s,;:.])(?:all\s+of|the\s+whole\s+of|whole\s+of|entire|everywhere\s+in|"
    r"across)\s+(?:the\s+)?" + _AREA + r"(?:\s+state)?(?=$|[\s,;:.!?])",
    re.IGNORECASE,
)
_WHOLE_AREA_SUFFIX = re.compile(
    r"(?:^|[\s,;:.])" + _AREA + r"\s+(?:state\s+)?"
    r"(?:as\s+a\s+whole|statewide|state\s*-?\s*wide)(?=$|[\s,;:.!?])",
    re.IGNORECASE,
)

# Words that mean the sentence is prose, not a place — "all of our customers in Lagos
# are students" describes an audience and must not retarget the campaign at a state.
_NOT_A_PLACE = {"our", "my", "your", "their", "his", "her", "its", "this", "that",
                "these", "those", "customers", "clients", "people", "buyers", "users",
                "them", "us", "it", "is", "are", "was", "were", "and", "with", "who",
                "they", "we", "you", "area", "areas", "places", "above", "budget"}


# Trailing politeness the capture would otherwise swallow into the place name:
# "all of Rivers state please" is Rivers, not "Rivers State Please".
_FILLER = {"please", "thanks", "thank", "now", "instead", "too", "also", "ok", "okay",
           "sha", "abeg", "biko"}


def whole_area_request(text: str) -> str:
    """The area a client asked to cover ENTIRELY, or "" if they asked no such thing.

    Deliberately strict: it matches a sentence that is ONLY this request, so "all of
    our customers in Lagos are students" is a brief, not a targeting instruction — the
    same discipline objectives.coerce() uses for a typed objective. The cost of a false
    positive is a campaign silently retargeted at a whole state.
    """
    several = several_whole_areas(re.sub(
        r"^\s*(?:all\s+of|the\s+whole\s+of|whole\s+of|entire|across)\s+", "", (text or "").strip(),
        flags=re.I))
    if several:
        return several
    raw = (text or "").strip().strip(".!?").replace("\u2019", "'")
    for pattern in (_WHOLE_AREA, _WHOLE_AREA_SUFFIX):
        hit = pattern.search(raw)
        if not hit:
            continue
        words = hit.group("area").split()
        while words and words[-1].lower() in _FILLER:
            words.pop()
        if not words or any(w.lower() in _NOT_A_PLACE for w in words):
            return ""
        area = " ".join(words).strip(" .-'")
        # "entire Ogun State" and "all of Ogun" are the same request; Meta's own
        # search names the region "Ogun", so the suffix is dropped here rather than
        # left to resolve as a different string.
        if area.lower().endswith(" state"):
            area = area[:-6].strip()
        if area.lower() in {"nigeria", "the country", "country"}:
            return "NG"
        return area.title()
    return ""


# A reply that is nothing but a state or major city. Asked "which city?", a client
# answers "Lagos" — not "all of Lagos" — and Jane took that as a cue to ask which
# pockets inside it, every time. Live-reported. Only a WHOLE reply counts: "Lagos" in a
# sentence is still read by the consultant, and a neighbourhood ("Ikeja") is a pocket.
_NG_REGIONS = {
    "abia", "adamawa", "akwa ibom", "anambra", "bauchi", "bayelsa", "benue", "borno",
    "cross river", "delta", "ebonyi", "edo", "ekiti", "enugu", "gombe", "imo", "jigawa",
    "kaduna", "kano", "katsina", "kebbi", "kogi", "kwara", "lagos", "nasarawa", "niger",
    "ogun", "ondo", "osun", "oyo", "plateau", "rivers", "sokoto", "taraba", "yobe",
    "zamfara", "abuja", "fct", "port harcourt", "ibadan", "benin", "benin city", "warri",
    "uyo", "calabar", "abeokuta", "ilorin", "jos", "owerri", "onitsha", "akure", "asaba",
}
_REGION_ALIASES = {"fct": "Abuja", "benin city": "Benin City"}
_REPLY_PADDING = {"in", "just", "only", "the", "state", "city", "metropolis"}


_AREA_LIST_SPLIT = re.compile(r"\s*(?:,|&|/|\band\b|\bplus\b)\s*", re.I)


def several_whole_areas(text: str) -> str:
    """"Lagos and Abuja" → "Lagos, Abuja": a reply naming two or more states or major
    cities and nothing else. Read as one place it matched nothing, so Jane fell back to
    Lagos neighbourhoods and Abuja was silently dropped. Live-reported."""
    pieces = [p for p in _AREA_LIST_SPLIT.split((text or "").strip(" .!?")) if p.strip()]
    if len(pieces) < 2:
        return ""
    names = [bare_place_answer(p) for p in pieces]
    if not all(names):
        return ""
    return ", ".join(dict.fromkeys(names))


def split_areas(city: str) -> list[str]:
    """The areas a GeoPlan city holds — one, or several from several_whole_areas()."""
    return [a.strip() for a in (city or "").split(",") if a.strip()]


def bare_place_answer(text: str) -> str:
    """The state or major city a reply consists of, or "" — see _NG_REGIONS."""
    raw = re.sub(r"[^a-z\s'-]", " ", (text or "").lower().replace("\u2019", "'"))
    words = [w for w in raw.split() if w not in _FILLER]
    while words and words[0] in _REPLY_PADDING:
        words.pop(0)
    while words and words[-1] in _REPLY_PADDING:
        words.pop()
    name = " ".join(words)
    if name not in _NG_REGIONS:
        return ""
    return _REGION_ALIASES.get(name, name.title())


def regions_named_in(text: str) -> list[str]:
    """Every state or major city named anywhere in `text`, in the order named."""
    hay = re.sub(r"[^a-z\s'-]", " ", (text or "").lower().replace("\u2019", "'"))
    found: list[tuple[int, str]] = []
    for name in sorted(_NG_REGIONS, key=len, reverse=True):
        for m in re.finditer(rf"(?<![a-z]){re.escape(name)}(?![a-z])", hay):
            found.append((m.start(), _REGION_ALIASES.get(name, name.title())))
            hay = hay[:m.start()] + " " * len(name) + hay[m.end():]
    return list(dict.fromkeys(n for _, n in sorted(found)))


def whole_area_answer(text: str) -> str:
    """A client reply that settles the geography as one whole area: "all of Lagos",
    "Lagos statewide", or just "Lagos" — or several: "Lagos and Abuja"."""
    return whole_area_request(text) or bare_place_answer(text) or several_whole_areas(text)


def whole_area_plan(area: str, mode: GeoMode = GeoMode.WATERING_HOLE) -> GeoPlan:
    """Cover the whole of one named area, because the client asked to.

    No pins by design. meta_targeting_from_geo_named() already resolves a pinless plan
    to the city, then its state — so the campaign targets exactly the area named, and
    nothing here has to understand Nigerian state boundaries to make that true.
    """
    return GeoPlan(
        mode=mode, city=area, pins=[], fallback_area=area,
        explanation=(f"Targeting all of {area}, as you asked. A wider area needs more "
                     f"budget to make an impression, so keep an eye on cost per result "
                     f"— if it climbs, narrowing to a few areas is the first thing to try."),
    )


async def geo_for_request(business_name: str, category: str, city: str,
                          goal: Goal = Goal.MESSAGES, description: str = "") -> GeoPlan:
    """Convenience: LLM proposes; if its names don't validate, fall back to the
    known-good gazetteer heuristic; Google-then-gazetteer geocodes."""
    # Asked for the whole area? Then there are no pockets to propose — skipping the
    # proposer honours the request AND saves the LLM call that would only be
    # thrown away.
    whole = whole_area_request(city)
    if whole:
        print(f"[Geo] client asked for all of {whole} — no pockets proposed", flush=True)
        return whole_area_plan(whole, decide_geo_mode(category, description))

    return await build_geo_plan(
        business_name, category, city,
        proposer=LLMPinProposer(), geocoder=CompositeGeocoder(),
        goal=goal, description=description,
        fallback_proposer=HeuristicPinProposer(),
    )


# ── Build the geo plan ────────────────────────────────────────────────────────

async def build_geo_plan(
    business_name: str,
    category: str,
    city: str,
    proposer: PinProposer,
    geocoder: Geocoder,
    goal: Goal = Goal.MESSAGES,
    description: str = "",
    max_pins: int = _MAX_POCKETS,
    fallback_proposer: Optional[PinProposer] = None,
) -> GeoPlan:
    """AI proposes named pockets → geocoder validates each → keep only validated pins.
    If the primary proposer's names don't validate, try the fallback proposer's
    known-good pins before giving up. If NOTHING validates, fall back to a broad area
    and say so — never pin an unvalidated place."""
    mode = decide_geo_mode(category, description)

    async def _validate(prop: PinProposer) -> list[GeoPin]:
        proposals = await prop.propose(business_name, category, city, mode, goal)
        out: list[GeoPin] = []
        for name, reason in proposals[:max_pins]:
            coord = await geocoder.geocode(name, city)
            if coord is None:
                continue   # NEVER pin an unvalidated place
            lat, lng, radius_km = coord
            out.append(GeoPin(name=name, lat=lat, lng=lng, radius_km=radius_km,
                              source=PinSource.GEOCODED, reason=reason))
        return out

    pins = await _validate(proposer)
    if not pins and fallback_proposer is not None:
        pins = await _validate(fallback_proposer)   # known-good gazetteer pins

    if not pins:
        # Nothing validated → broad, honest fallback to the city itself.
        fallback = city or "the wider area"
        return GeoPlan(
            mode=mode, city=city, pins=[], fallback_area=fallback,
            explanation=(f"I couldn't confirm specific streets, so I'm targeting {fallback} "
                         f"broadly rather than guess a location that might not exist."),
        )

    return GeoPlan(mode=mode, city=city, pins=pins,
                   explanation=_explain(mode, city, pins))


def places_named_in(text: str) -> list[str]:
    """Every known neighbourhood named in `text`, in the order named, longest match
    first so "lekki phase 1" is one place, not "lekki" too."""
    hay = f" {(text or '').lower()} "
    found: list[tuple[int, str]] = []
    for name in sorted(_LAGOS_PLACES, key=len, reverse=True):
        for m in re.finditer(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9])", hay):
            found.append((m.start(), name.title()))
            hay = hay[:m.start()] + " " * len(name) + hay[m.end():]
    return list(dict.fromkeys(n for _, n in sorted(found)))


def place_named_in(text: str) -> Optional[str]:
    """The known place a free-text audience names, or None.

    Deterministic, because the alternative was not reliable: when a client types
    "gym owners lekki aged 20-25" into the plan picker, the place they named IS the
    campaign's geography, but asking the consultant to honour it only worked
    sometimes — live-observed picking Ikeja (from the earlier brief) over the Lekki
    the client had just typed, and even explaining itself as "focusing on Ikeja since
    it's specified as the budget location". Prompt wording cannot guarantee a
    property like this, so it is matched in code instead.

    Longest name first, so "lekki phase 1" beats "lekki". Word-boundary matched, so
    "ikeja" in "ikejawhatever" doesn't count. Gazetteer-only and offline: an unknown
    place returns None and the consultant's own read stands, exactly as before.
    """
    hay = f" {(text or '').lower().strip()} "
    if not hay.strip():
        return None
    for name in sorted(_LAGOS_PLACES, key=len, reverse=True):
        if re.search(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9])", hay):
            return name.title()
    return None


async def meta_targeting_from_geo_named(
    geo: Optional[GeoPlan], region: str = "", access_token: str = ""
) -> dict:
    """Targeting built ONLY from locations Meta can name — never a coordinate.

    Ads Manager renders a `custom_location` as "(6.6018, 3.3515) + 3 km". That is the
    one part of the ad a client most wants to check — where their money goes — and a
    raw coordinate makes it unverifiable to them and to us. So this function has no
    path that emits one, by construction rather than by preference.

    A pocket becomes a target only when Meta's own search returns a match IN THE SAME
    REGION (see geo_names: "Yaba" resolves to Katsina State, 700km from the Lagos
    district meant). A pocket Meta has no key for — "Computer Village", "Admiralty
    Way" — is dropped, not pinned.

    Dropping every pocket would leave no geo_locations at all, which Meta rejects, so
    the fallback widens through named steps: the campaign's city, then its state, then
    Nigeria. Each is broader than the planner intended and each is legible, which is
    the trade this function exists to make.
    """
    from .geo_names import (field_for_type, region_for, resolve_named_location,
                            resolve_region)

    # A pin now needs a NAME, not coordinates: targeting is resolved by name and a
    # coordinate is never sent. Requiring lat/lng here would silently drop a location
    # the client typed themselves in the review step, which has no coordinates at all.
    pins = [p for p in (geo.pins if geo else []) if (p.name or "").strip()]
    city = (geo.city if geo else "") or region

    # Callers pass the campaign's CITY, but Meta reports every hit's region as the
    # STATE — so matching pockets against "Ikeja" rejected Opebi and Alausa, both real
    # targetable locations, and dropped the campaign to nationwide. Live-reported.
    # Resolve the state once and guard on that. Falls back to the city itself, which
    # is already correct when the city IS a state ("Lagos").
    expected = region
    if region:
        try:
            expected = await region_for(region, access_token) or region
        except Exception as e:
            print(f"[Geo] could not resolve the state for {region!r}: {e}", flush=True)

    geo_locations: dict = {}
    dropped: list[str] = []
    for pin in pins:
        named = None
        if expected:
            try:
                named = await resolve_named_location(pin.name, expected, access_token)
            except Exception as e:
                print(f"[Geo] name lookup failed for {pin.name!r}: {e}", flush=True)
        if named:
            # NO radius on a named key. Meta rejects one outright — "The geographical
            # radius that you've selected isn't within the specified bounds" for a
            # city, an invalid-targeting-spec error for a neighbourhood — because a
            # named location carries its own boundary. Live-verified 2026-09-17.
            #
            # Losing our radius costs nothing real: Meta's own delivery estimate
            # barely responds to it. A 1km pin on Ikeja estimates 7.2M people and an
            # 80km pin 9.7M, while the NAMED Ikeja estimates 5.5k — so the boundary
            # constrains delivery far better than the radius ever did.
            geo_locations.setdefault(field_for_type(named["type"]), []).append(
                {"key": named["key"]}
            )
        else:
            dropped.append(pin.name)

    if dropped:
        print(f"[Geo] unnameable, dropped from targeting: {', '.join(dropped)}", flush=True)

    if geo_locations:
        return {"geo_locations": geo_locations}

    if len(split_areas(city)) > 1:
        return await _several_areas_targeting(split_areas(city), access_token)

    # Nothing resolved. Widen to the city itself, which is usually nameable even when
    # its districts are not — `city` doubles as its own expected region here so the
    # Yaba/Katsina guard still applies.
    if city:
        try:
            named_city = await resolve_named_location(city, expected or city, access_token)
        except Exception as e:
            print(f"[Geo] city fallback failed for {city!r}: {e}", flush=True)
            named_city = None
        if named_city:
            print(f"[Geo] no pocket could be named — widened to {named_city['name']}", flush=True)
            return {"geo_locations": {field_for_type(named_city["type"]): [{"key": named_city["key"]}]}}

        try:
            named_region = await resolve_region(city, access_token)
        except Exception as e:
            print(f"[Geo] region fallback failed for {city!r}: {e}", flush=True)
            named_region = None
        if named_region:
            print(f"[Geo] no pocket or city could be named — widened to {named_region['name']}", flush=True)
            return {"geo_locations": {"regions": [{"key": named_region["key"]}]}}

    print("[Geo] nothing nameable — falling back to country-wide NG", flush=True)
    return {"geo_locations": {"countries": ["NG"]}}


async def _several_areas_targeting(areas: list[str], access_token: str) -> dict:
    """Every whole area the client named ("Lagos, Abuja"), each as its own named city or
    state. One that Meta can't name is dropped; if none can, Nigeria-wide."""
    from .geo_names import field_for_type, resolve_named_location, resolve_region

    geo_locations: dict = {}
    for area in areas:
        try:
            named = await resolve_named_location(area, area, access_token)
            if named:
                geo_locations.setdefault(field_for_type(named["type"]), []).append({"key": named["key"]})
                continue
            region = await resolve_region(area, access_token)
            if region:
                geo_locations.setdefault("regions", []).append({"key": region["key"]})
                continue
        except Exception as e:
            print(f"[Geo] lookup failed for {area!r}: {e}", flush=True)
        print(f"[Geo] {area!r} could not be named — dropped from targeting", flush=True)
    if geo_locations:
        return {"geo_locations": geo_locations}
    print("[Geo] none of the named areas resolved — falling back to country-wide NG", flush=True)
    return {"geo_locations": {"countries": ["NG"]}}


def _explain(mode: GeoMode, city: str, pins: list[GeoPin]) -> str:
    names = ", ".join(p.name for p in pins)
    where = "where your customers gather" if mode == GeoMode.WATERING_HOLE \
        else "around your area"
    lead = pins[0].reason or f"that's {where}"
    return (f"I'm pinning {names} in {city} — {lead}. "
            f"Tight pins like these concentrate your budget on the people who matter "
            f"instead of the whole {city}.")


async def widen_targeting(targeting: dict, city: str, access_token: str = "") -> Optional[dict]:
    """The next-broader geography for an audience Meta refuses to deliver to.

    Named areas carry their real boundaries, which are far smaller than the radius pins
    they replaced — a named neighbourhood estimates thousands where a 2km pin estimated
    hundreds of thousands. Stack three of those against a detailed interest list and
    Meta rejects the ad set outright: "The configured audience is not valid — Broaden
    your audience" (code=100, subcode=2446395). Live-reported.

    Widens one rung at a time — neighbourhoods/subcities give way to the city, the city
    to its state, the state to the country — so the campaign lands at the tightest
    geography Meta will actually serve rather than the tightest one we can name.

    Returns None when there is nothing broader left to try.
    """
    from .geo_names import field_for_type, region_for, resolve_named_location, resolve_region

    geo = dict((targeting or {}).get("geo_locations") or {})
    rest = {k: v for k, v in (targeting or {}).items() if k != "geo_locations"}

    if geo.get("countries"):
        return None   # already as broad as geography goes

    narrow = any(geo.get(f) for f in ("neighborhoods", "subcities"))
    if narrow and city:
        expected = ""
        try:
            expected = await region_for(city, access_token) or city
        except Exception:
            expected = city
        hit = await resolve_named_location(city, expected, access_token)
        if hit:
            return {**rest, "geo_locations": {field_for_type(hit["type"]): [{"key": hit["key"]}]}}

    if (geo.get("cities") or narrow) and city:
        hit = await resolve_region(city, access_token)
        if not hit:
            try:
                state = await region_for(city, access_token)
            except Exception:
                state = ""
            hit = await resolve_region(state, access_token) if state else None
        if hit:
            return {**rest, "geo_locations": {"regions": [{"key": hit["key"]}]}}

    return {**rest, "geo_locations": {"countries": ["NG"]}}
