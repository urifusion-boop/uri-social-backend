"""
Unit tests for audience_targeting.py — translating Jane's free-text audience call
(PlanVariant.audience_segment / the brand's target_audience) into Meta's actual
age_min/age_max/genders/flexible_spec targeting fields.

Live-reported bug this exists to fix: the real launched ad set always shipped
broad (all ages, all genders, no interests) regardless of Jane's audience
reasoning — that reasoning was only ever text, shown in the plan card, never
translated into what Meta's ad set accepts. openai and Meta's targeting-search
Graph endpoint are both mocked, mirroring test_jane_ads_plan_variants.py's pattern.
"""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

from app.agents.jane_ads.audience_targeting import resolve_audience_targeting


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def _mock_openai_response(content: dict):
    resp = MagicMock()
    resp.choices = [MagicMock(message=MagicMock(content=json.dumps(content)))]
    return resp


def _mock_httpx_get(results_by_query: dict[str, dict]):
    """Meta's GET /search?type=adinterest — one canned response per `q` param,
    a fallback empty result for anything else."""
    client = AsyncMock()

    async def _get(url, params=None, **kw):
        q = (params or {}).get("q", "")
        r = MagicMock()
        r.json = lambda: results_by_query.get(q, {"data": []})
        return r

    client.get = AsyncMock(side_effect=_get)
    return client


def test_empty_text_returns_broad_no_api_calls():
    with patch("openai.AsyncOpenAI") as mock_client_cls:
        assert _run(resolve_audience_targeting("   ", "tok")) == {}
    mock_client_cls.assert_not_called()


def test_no_openai_key_returns_broad():
    with patch("app.agents.jane_ads.audience_targeting.settings") as mock_settings:
        mock_settings.jane_ads_openai_key = ""
        assert _run(resolve_audience_targeting("young professionals", "tok")) == {}


def test_extracts_age_gender_and_resolves_interests():
    payload = {
        "age_min": 25, "age_max": 40, "gender": "female",
        "interest_keywords": ["Skincare", "Online shopping"],
    }
    mock_create = AsyncMock(return_value=_mock_openai_response(payload))
    results = {
        "Skincare": {"data": [{"id": "6003139266461", "name": "Skincare"}]},
        "Online shopping": {"data": [{"id": "6003348604581", "name": "Online shopping"}]},
    }
    with patch("openai.AsyncOpenAI") as mock_client_cls, \
         patch("httpx.AsyncClient") as mock_http_cls:
        mock_client_cls.return_value.chat.completions.create = mock_create
        mock_http = _mock_httpx_get(results)
        mock_http_cls.return_value.__aenter__.return_value = mock_http
        targeting = _run(resolve_audience_targeting("young women who shop online for skincare", "tok"))

    assert targeting["age_min"] == 25
    assert targeting["age_max"] == 40
    assert targeting["genders"] == [2]
    assert targeting["flexible_spec"] == [{"interests": [
        {"id": "6003139266461", "name": "Skincare"},
        {"id": "6003348604581", "name": "Online shopping"},
    ]}]


def test_no_age_or_gender_skew_omits_those_keys():
    # Most audience descriptions ("small businesses launching their first online
    # campaign") imply no demographic skew at all — must not invent one.
    payload = {"age_min": None, "age_max": None, "gender": "all", "interest_keywords": []}
    mock_create = AsyncMock(return_value=_mock_openai_response(payload))
    with patch("openai.AsyncOpenAI") as mock_client_cls:
        mock_client_cls.return_value.chat.completions.create = mock_create
        targeting = _run(resolve_audience_targeting(
            "small businesses launching their first online campaign", "tok"))
    assert targeting == {}


def test_out_of_range_age_is_ignored():
    # A model-hallucinated age outside Meta's sane ad-targeting bounds (or a
    # reversed range) must not reach the real ad set.
    payload = {"age_min": 10, "age_max": 90, "gender": "all", "interest_keywords": []}
    mock_create = AsyncMock(return_value=_mock_openai_response(payload))
    with patch("openai.AsyncOpenAI") as mock_client_cls:
        mock_client_cls.return_value.chat.completions.create = mock_create
        targeting = _run(resolve_audience_targeting("everyone, really", "tok"))
    assert "age_min" not in targeting and "age_max" not in targeting


def test_unresolvable_interest_is_dropped_not_invented():
    payload = {"age_min": None, "age_max": None, "gender": "all",
               "interest_keywords": ["Not a real interest at all"]}
    mock_create = AsyncMock(return_value=_mock_openai_response(payload))
    with patch("openai.AsyncOpenAI") as mock_client_cls, \
         patch("httpx.AsyncClient") as mock_http_cls:
        mock_client_cls.return_value.chat.completions.create = mock_create
        mock_http = _mock_httpx_get({})  # no query matches → empty results
        mock_http_cls.return_value.__aenter__.return_value = mock_http
        targeting = _run(resolve_audience_targeting("a very made-up niche", "tok"))
    assert "flexible_spec" not in targeting


def test_one_bad_interest_lookup_does_not_block_the_others():
    payload = {"age_min": None, "age_max": None, "gender": "all",
               "interest_keywords": ["Broken keyword", "Small business"]}
    mock_create = AsyncMock(return_value=_mock_openai_response(payload))
    client = AsyncMock()

    async def _get(url, params=None, **kw):
        if params.get("q") == "Broken keyword":
            raise RuntimeError("Graph API down for this one")
        r = MagicMock()
        r.json = lambda: {"data": [{"id": "6003107902433", "name": "Small business"}]}
        return r

    client.get = AsyncMock(side_effect=_get)
    with patch("openai.AsyncOpenAI") as mock_client_cls, \
         patch("httpx.AsyncClient") as mock_http_cls:
        mock_client_cls.return_value.chat.completions.create = mock_create
        mock_http_cls.return_value.__aenter__.return_value = client
        targeting = _run(resolve_audience_targeting("small business owners", "tok"))
    assert targeting["flexible_spec"] == [{"interests": [{"id": "6003107902433", "name": "Small business"}]}]


def test_openai_outage_returns_broad_never_raises():
    with patch("openai.AsyncOpenAI", side_effect=Exception("down")):
        targeting = _run(resolve_audience_targeting("young professionals", "tok"))
    assert targeting == {}


def test_prompt_still_forbids_age_derived_interests():
    from app.agents.jane_ads.audience_targeting import _extraction_prompt
    lowered = _extraction_prompt("gym owners in lekki aged 20-25").lower()
    assert "what this audience does, sells, or buys" in lowered
    assert "never derive one" in lowered


# ── Meta's own search ranking is not trustworthy — match lexically and reject ──

def test_unrelated_top_hit_is_rejected_not_shipped():
    """Live-confirmed: searching "Gym" with limit=1 returned "Hip-hop music (music)"
    as the single top hit, and it shipped on a real ad set aimed at gym owners. The
    same term with a bigger limit doesn't return it at all, so Meta's ranking can't
    be taken on trust."""
    from app.agents.jane_ads.audience_targeting import _match_score
    assert _match_score("Gym", "Hip-hop music (music)") == 0
    assert _match_score("Health club", "Government (government agency)") == 0
    assert _match_score("Catering", "India") == 0


def test_exact_and_containing_matches_score_above_partial():
    from app.agents.jane_ads.audience_targeting import _match_score
    # Meta's trailing category parenthetical isn't part of the name for matching.
    assert _match_score("Health club", "Health club (fitness)") == 3
    assert _match_score("wedding planning", "wedding planning (weddings)") == 3
    assert _match_score("Gym", "Gold's Gym") == 2          # has every word we asked
    assert _match_score("Personal trainer", "Jillian Michaels (personal trainer)") == 0
    assert _match_score("Health club", "Youfit Health Clubs") == 1   # partial only


def test_generic_interest_beats_a_brand_with_the_same_words():
    """Among equally-scoring hits the plainest name wins, so a real category is
    preferred over a brand or person that happens to contain the words."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from app.agents.jane_ads.audience_targeting import _resolve_interest

    client = AsyncMock()
    r = MagicMock()
    r.json = lambda: {"data": [
        {"id": "1", "name": "Hip-hop music (music)"},              # unrelated -> 0
        {"id": "2", "name": "Goodlife Health Clubs, Australia"},   # partial
        {"id": "3", "name": "Health club (fitness)"},              # exact
    ]}
    client.get = AsyncMock(return_value=r)
    hit = asyncio.get_event_loop().run_until_complete(
        _resolve_interest(client, "https://graph", "tok", "Health club"))
    assert hit == {"id": "3", "name": "Health club (fitness)"}


def test_all_hits_unrelated_yields_nothing_rather_than_a_wrong_interest():
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from app.agents.jane_ads.audience_targeting import _resolve_interest

    client = AsyncMock()
    r = MagicMock()
    r.json = lambda: {"data": [{"id": "1", "name": "Hip-hop music (music)"},
                               {"id": "2", "name": "Reality television personalities"}]}
    client.get = AsyncMock(return_value=r)
    hit = asyncio.get_event_loop().run_until_complete(
        _resolve_interest(client, "https://graph", "tok", "Gym"))
    assert hit is None   # broader beats wrong


def test_interests_meta_reports_invalid_are_dropped_before_launch():
    """Live-caught on a real launch: search returned "QC School of Event and Wedding
    Planning" for a wedding audience, and ad-set creation then failed outright —
    "Some detailed targeting options have been combined" (code=100, subcode=1870247).
    A deprecated interest doesn't degrade targeting, it stops the campaign going live."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from app.agents.jane_ads.audience_targeting import _drop_invalid_interests

    client = AsyncMock()
    r = MagicMock()
    r.json = lambda: {"data": [
        {"id": "6012250005972", "name": "QC School of Event and Wedding Planning", "valid": False},
        {"id": "6003092932417", "name": "Event management (event planning)", "valid": True},
    ]}
    client.get = AsyncMock(return_value=r)
    kept = asyncio.get_event_loop().run_until_complete(_drop_invalid_interests(
        client, "https://graph", "tok",
        [{"id": "6012250005972", "name": "QC School of Event and Wedding Planning"},
         {"id": "6003092932417", "name": "Event management (event planning)"}]))
    assert kept == [{"id": "6003092932417", "name": "Event management (event planning)"}]


def test_unknown_validity_is_kept_rather_than_silently_dropped():
    # If Meta doesn't report on an id, assume it's fine — losing a good interest to a
    # patchy response is worse than the rare deprecated one slipping through.
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from app.agents.jane_ads.audience_targeting import _drop_invalid_interests

    client = AsyncMock()
    r = MagicMock()
    r.json = lambda: {"data": []}
    client.get = AsyncMock(return_value=r)
    given = [{"id": "1", "name": "Fitness and wellness (fitness)"}]
    kept = asyncio.get_event_loop().run_until_complete(
        _drop_invalid_interests(client, "https://graph", "tok", given))
    assert kept == given


def test_partial_only_matches_are_rejected_now_that_lists_are_longer():
    """Live-observed once the keyword list grew to 6-10: "Sports and recreation"
    resolved to "Swimming and water sports" on a single shared word, and
    "Health and wellness" to a university's wellness centre. A keyword that resolves
    to nothing just leaves the ad broader, which is the safe direction."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from app.agents.jane_ads.audience_targeting import _resolve_interest

    client = AsyncMock()
    r = MagicMock()
    r.json = lambda: {"data": [{"id": "1", "name": "Swimming and water sports (sport)"}]}
    client.get = AsyncMock(return_value=r)
    hit = asyncio.get_event_loop().run_until_complete(
        _resolve_interest(client, "https://graph", "tok", "Sports and recreation"))
    assert hit is None


def test_the_interest_cap_allows_a_full_targeting_group():
    """Meta ORs interests inside one flexible_spec entry, so more relevant ones widen
    reach within the same audience. A hand-built ad set for the same buyers carried
    seven; the old cap of five was leaving reachable people out."""
    from app.agents.jane_ads.audience_targeting import _MAX_INTERESTS
    assert _MAX_INTERESTS >= 10


def test_prompt_asks_for_a_full_list_not_two_or_three():
    from app.agents.jane_ads.audience_targeting import _extraction_prompt
    lowered = _extraction_prompt("small business owners").lower()
    assert "6-10" in lowered


# ── Works and people are not ad categories ───────────────────────────────────
#
# Live-observed on a real launched ad set: "Real Estate" resolved to "Real Estate
# (band)" and "Home Improvement" to "Home Improvement (TV series)", so the campaign
# targeted fans of an indie band and a 1990s sitcom. Both carry a parenthetical, which
# is the signal the ranking uses to prefer Meta's genuine categories — so the
# parenthetical alone cannot separate them.

def test_a_band_is_never_chosen_over_the_real_category():
    from app.agents.jane_ads.audience_targeting import _is_entity_hit
    assert _is_entity_hit({"name": "Real Estate (band)"}) is True
    assert _is_entity_hit({"name": "Home Improvement (TV series)"}) is True
    assert _is_entity_hit({"name": "Barbershop (film)"}) is True


def test_genuine_categories_are_kept():
    from app.agents.jane_ads.audience_targeting import _is_entity_hit
    for name in ("Home improvement (home and garden)", "Small business (business and finance)",
                 "Cosmetics (personal care)", "Digital marketing (marketing)",
                 "Real estate license"):
        assert _is_entity_hit({"name": name}) is False, name


def test_metas_own_topic_catches_entities_with_no_parenthetical():
    """The second signal, for a hit whose parenthetical is absent or unrecognised: a
    business audience is essentially never served by an entertainment entity."""
    from app.agents.jane_ads.audience_targeting import _is_entity_hit
    assert _is_entity_hit({"name": "Barbershop music", "topic": "News and entertainment"}) is True
    assert _is_entity_hit({"name": "Small business", "topic": "Business and industry"}) is False


# ── Live-reported 2026-11-30: detailed targeting held only interests and behaviours ──

def test_job_titles_and_industries_join_the_same_or_group():
    """A sales ad's detailed targeting had nothing on job titles or industries. They
    are resolved through Meta's own search and ride in the one flexible_spec entry, so
    they widen the audience alongside the interests rather than narrowing it."""
    payload = {
        "interest_keywords": ["Small business"],
        "behaviour_keywords": ["Engaged shoppers"],
        "job_title_keywords": ["Business owner", "Founder", "Astronaut"],
        "industry_keywords": ["Management"],
    }
    mock_create = AsyncMock(return_value=_mock_openai_response(payload))
    results = {
        "Small business": {"data": [{"id": "1", "name": "Small business"}]},
        "Engaged shoppers": {"data": [{"id": "2", "name": "Engaged Shoppers", "type": "behaviors"}]},
        "Business owner": {"data": [{"id": "3", "name": "Business Owner"},
                                    {"id": "9", "name": "Owner"}]},
        "Founder": {"data": [{"id": "4", "name": "Founder"}]},
        # Nothing that matches: left out, never invented.
        "Astronaut": {"data": [{"id": "8", "name": "Pilot"}]},
        "Management": {"data": [{"id": "5", "name": "Management", "type": "industries"}]},
    }
    with patch("openai.AsyncOpenAI") as mock_client_cls, \
         patch("httpx.AsyncClient") as mock_http_cls:
        mock_client_cls.return_value.chat.completions.create = mock_create
        mock_http_cls.return_value.__aenter__.return_value = _mock_httpx_get(results)
        targeting = _run(resolve_audience_targeting("small business owners who buy marketing", "tok"))

    [spec] = targeting["flexible_spec"]
    assert spec["interests"] == [{"id": "1", "name": "Small business"}]
    assert spec["behaviors"] == [{"id": "2", "name": "Engaged Shoppers"}]
    assert spec["work_positions"] == [{"id": "3", "name": "Business Owner"},
                                      {"id": "4", "name": "Founder"}]
    assert spec["industries"] == [{"id": "5", "name": "Management"}]


def test_prompt_asks_for_job_titles_industries_and_buying_behaviour():
    from app.agents.jane_ads.audience_targeting import _extraction_prompt
    prompt = _extraction_prompt("anyone")
    assert "job_title_keywords" in prompt
    assert "industry_keywords" in prompt
    assert "BUYING behaviour" in prompt
