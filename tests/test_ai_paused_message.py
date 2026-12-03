"""
Live-reported 2026-12-01 on staging: the OpenAI account ran out of credit and the wizard's Ads
step said "Jane couldn't make that ad just now. Try again shortly." Trying again could never
help, and nobody on the team was told: OpenAI's error now reads "You have no credits remaining"
with no "insufficient_quota" in it, which is all every out-of-credit check looked for.

Now the error is recognised in both wordings (so the admin alert and email fire), and while the
account is out of credit the owner reads that it's on our side and the team knows.
"""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from mongomock_motor import AsyncMongoMockClient

from app.agents.jane_ads import ad_previews as P
from app.agents.jane_ads.models import AdCreative
from app.core import ai_credit
from app.core.ai_credit import AI_PAUSED, NOT_CHARGED, is_out_of_credit, unavailable_message
from app.jobs.worker import JobError
from tests.test_wizard_ad_previews import _Credits, _maker, _start, _work

STAGING_ERROR = ("Error code: 429 - You have no credits remaining. Add credits to continue using the API at "
                 "https://platform.openai.com/settings/organization/billing/.")
OLD_ERROR = ("Error code: 429 - {'error': {'message': 'You exceeded your current quota, please check your plan "
             "and billing details.', 'type': 'insufficient_quota', 'code': 'insufficient_quota'}}")
RATE_LIMIT = ("Error code: 429 - {'error': {'message': 'Rate limit reached for gpt-4o-mini', "
              "'type': 'requests', 'code': 'rate_limit_exceeded'}}")


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def _db():
    return AsyncMongoMockClient()["test_ai_paused"]


def _alert(db, minutes_ago=1, dismissed=False):
    now = datetime.utcnow()
    _run(db["platform_alerts"].insert_one({
        "kind": ai_credit.ALERT_KIND, "last_seen": now - timedelta(minutes=minutes_ago),
        "dismissed_at": now if dismissed else None}))


def test_both_wordings_of_out_of_credit_are_recognised_and_a_rate_limit_is_not():
    assert is_out_of_credit(STAGING_ERROR)
    assert is_out_of_credit(RuntimeError(OLD_ERROR))
    assert not is_out_of_credit(RATE_LIMIT)
    assert not is_out_of_credit(None)


def test_the_paused_message_shows_only_while_the_alert_is_live():
    usual = "Try again shortly."
    db = _db()
    assert _run(unavailable_message(db, usual)) == usual  # no alert: an ordinary hiccup
    _alert(db, minutes_ago=2)
    assert _run(unavailable_message(db, usual)) == AI_PAUSED
    assert _run(unavailable_message(db, usual, not_charged=True)) == AI_PAUSED + NOT_CHARGED

    stale = _db()
    _alert(stale, minutes_ago=60)  # topped up since: nothing has failed for an hour
    assert _run(unavailable_message(stale, usual)) == usual
    fixed = _db()
    _alert(fixed, dismissed=True)  # an admin marked it fixed
    assert _run(unavailable_message(fixed, usual)) == usual
    # The error itself is enough, even before any alert was stored.
    assert _run(unavailable_message(_db(), usual, error=STAGING_ERROR)) == AI_PAUSED


def _no_picture_maker():
    """What staging did: every OpenAI call failed inside the ad maker, which logs and returns
    an ad with no picture (the failure never reaches the preview job as an exception)."""
    async def make(*a, **kw):
        return AdCreative(image_url=None, headline="", primary_text="")
    return make


def test_the_ads_step_says_its_paused_on_our_side_when_openai_is_out_of_credit():
    db, credits = _db(), _Credits()
    rec = _start(db, credits, count=1)
    _alert(db)  # raised by the copy writer's failed call, moments before
    job = {"payload": {"preview_id": rec["id"]}, "attempts": 2, "max_attempts": 2}
    with pytest.raises(JobError) as caught:
        _work(db, credits, _no_picture_maker(), job=job)
    out = _run(P.get(db, "b1", rec["id"]))
    assert out["status"] == "failed"
    assert out["error"] == caught.value.args[0] == AI_PAUSED + NOT_CHARGED
    assert "Try again shortly" not in out["error"] and credits.charged == []


def test_an_out_of_credit_error_reaching_the_job_reads_the_same():
    db, credits = _db(), _Credits()
    rec = _start(db, credits, count=1)

    async def make(*a, **kw):
        raise RuntimeError(STAGING_ERROR)
    job = {"payload": {"preview_id": rec["id"]}, "attempts": 2, "max_attempts": 2}
    with pytest.raises(JobError):
        _work(db, credits, make, job=job)
    assert _run(P.get(db, "b1", rec["id"]))["error"] == AI_PAUSED + NOT_CHARGED


def test_an_ordinary_failure_still_says_try_again():
    db, credits = _db(), _Credits()
    rec = _start(db, credits, count=1)
    job = {"payload": {"preview_id": rec["id"]}, "attempts": 2, "max_attempts": 2}
    with pytest.raises(JobError):
        _work(db, credits, _maker([], fail_at=1), job=job)
    assert _run(P.get(db, "b1", rec["id"]))["error"] == P._UNAVAILABLE


def test_the_admin_alert_fires_on_the_new_wording(monkeypatch):
    """AIService's own out-of-credit branch: it used to miss the new wording entirely."""
    from app.services import AIService as S

    raised = []

    async def alert(msg):
        raised.append(msg)
    monkeypatch.setattr(S, "_alert_openai_out_of_credit", alert)

    def create(**kw):
        raise RuntimeError(STAGING_ERROR)
    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(S, "client", fake)
    request = SimpleNamespace(model="gpt-4o-mini", messages=[], temperature=0, max_tokens=None)
    out = _run(S.AIService.chat_completion(request))
    assert raised and "quota" in out["error"]
