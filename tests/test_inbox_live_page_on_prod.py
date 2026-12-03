"""Live 2026-12-03: Uri ran an ad pointing to Messenger. Production passed every message for the
Uri workspace to staging (it was a staging-owned workspace by default), and staging's Onebox
trial had ended, so the AI was blocked without a word on screen. Nobody answered anyone."""
import asyncio

from bson import ObjectId
from mongomock_motor import AsyncMongoMockClient

from app.agents.inbox import agent, forward, onebox
from app.agents.inbox.router import _agent_view


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


async def _lookup_uri(account_id):
    return {"workspace_id": "brnd_personal_1f38e754-f879-4c57-8faa-9d1da592fee1"}


def test_no_workspace_is_handed_to_staging_unless_one_is_named(monkeypatch):
    monkeypatch.delenv("META_STAGING_WORKSPACES", raising=False)
    monkeypatch.setenv("APP_ENV", "production")
    events = [{"external_account_id": "page-1"}]
    assert forward.staging_workspaces() == set()
    assert _run(forward.claimed_by_staging(events, _lookup_uri)) is False
    assert forward.forward_url(claimed=False) == ""          # production answers it itself


def test_a_named_workspace_still_goes_to_staging(monkeypatch):
    monkeypatch.setenv("META_STAGING_WORKSPACES", "brnd_personal_1f38e754-f879-4c57-8faa-9d1da592fee1")
    assert _run(forward.claimed_by_staging([{"external_account_id": "page-1"}], _lookup_uri)) is True


def test_the_inbox_is_told_when_the_ai_was_blocked():
    view = _agent_view({"needs_human": True, "ai_blocked": "no_subscription",
                        "handoff_reason": onebox.REASONS["no_subscription"]})
    assert view["ai_blocked"] == "no_subscription" and view["intent"] == ""
    # Once the conversation no longer needs a person, an old block is not shown.
    assert _agent_view({"needs_human": False, "ai_blocked": "no_subscription"})["ai_blocked"] == ""


def test_a_message_that_gets_past_the_gate_clears_an_old_block(monkeypatch):
    db = AsyncMongoMockClient()["t_blocked"]
    cid = ObjectId()
    _run(db[agent.CONVERSATIONS].insert_one({"_id": cid, "workspace_id": "ws", "ai_blocked": "no_subscription"}))
    monkeypatch.setattr(onebox, "ENFORCE", False)

    async def rules_none(*a, **k):
        return None

    async def nothing(*a, **k):
        return {"status": "skipped"}

    from app.agents.inbox import rules
    monkeypatch.setattr(rules, "run_rules", rules_none)
    monkeypatch.setattr(agent, "send_fixed_replies", nothing)
    monkeypatch.setattr(agent, "_process_inbound", nothing)
    _run(agent.process_inbound(db, "ws", str(cid), "m1"))
    assert "ai_blocked" not in _run(db[agent.CONVERSATIONS].find_one({"_id": cid}))
