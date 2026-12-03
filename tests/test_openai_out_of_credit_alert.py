"""
Staging, 2026-12-01: the OpenAI account ran out of credit and no admin alert or email fired.
OpenAI's error now reads "You have no credits remaining" with no "insufficient_quota" in it,
which is all every out-of-credit check looked for. Both wordings are recognised now.
"""
import asyncio
from types import SimpleNamespace

from app.core.ai_credit import is_out_of_credit

STAGING_ERROR = ("Error code: 429 - You have no credits remaining. Add credits to continue using the API at "
                 "https://platform.openai.com/settings/organization/billing/.")
OLD_ERROR = ("Error code: 429 - {'error': {'message': 'You exceeded your current quota, please check your plan "
             "and billing details.', 'type': 'insufficient_quota', 'code': 'insufficient_quota'}}")
RATE_LIMIT = ("Error code: 429 - {'error': {'message': 'Rate limit reached for gpt-4o-mini', "
              "'type': 'requests', 'code': 'rate_limit_exceeded'}}")


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def test_both_wordings_of_out_of_credit_are_recognised_and_a_rate_limit_is_not():
    assert is_out_of_credit(STAGING_ERROR)
    assert is_out_of_credit(RuntimeError(OLD_ERROR))
    assert not is_out_of_credit(RATE_LIMIT)
    assert not is_out_of_credit(None)


def test_the_admin_alert_fires_on_the_new_wording(monkeypatch):
    from app.services import AIService as S

    raised = []

    async def alert(msg):
        raised.append(msg)
    monkeypatch.setattr(S, "_alert_openai_out_of_credit", alert)

    def create(**kw):
        raise RuntimeError(STAGING_ERROR)
    monkeypatch.setattr(S, "client", SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    request = SimpleNamespace(model="gpt-4o-mini", messages=[], temperature=0, max_tokens=None)
    out = _run(S.AIService.chat_completion(request))
    assert raised == [STAGING_ERROR] and "quota" in out["error"]
