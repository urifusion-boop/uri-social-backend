"""Daily WhatsApp number check: a number that stops working is saved as broken, the owner
hears once (not every day), Meta being busy is never reported as broken, and the
Connections list asks for Reconnect."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.agents.inbox import whatsapp
from app.agents.inbox.entities import CHANNEL_ACCOUNTS

mongomock_motor = pytest.importorskip("mongomock_motor")

WS = "brnd_personal_user-1"


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _resp(body, status=200):
    return MagicMock(json=MagicMock(return_value=body), status_code=status)


def _client(*responses):
    client = MagicMock()
    client.request = AsyncMock(side_effect=list(responses))
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


GOOD = {"display_phone_number": "+234 800 000 0000", "verified_name": "Shop", "quality_rating": "GREEN",
        "name_status": "APPROVED"}
DEAD = {"error": {"message": "Error validating access token: Session has expired", "code": 190}}
BUSY = {"error": {"message": "An unexpected error has occurred. Please retry", "code": 2, "is_transient": True}}


async def _db(health=None):
    db = mongomock_motor.AsyncMongoMockClient()["t"]
    row = {"workspace_id": WS, "platform": "whatsapp", "external_account_id": "pn-1",
           "access_token": "tok", "display_phone_number": "+234 800 000 0000", "name": "Shop"}
    if health is not None:
        row["health"] = health
    await db[CHANNEL_ACCOUNTS].insert_one(row)
    return db


def _check(db, *responses):
    notify = AsyncMock(return_value={"email": {"sent": True}})
    clients = [_client(r) if not isinstance(r, list) else _client(*r) for r in responses]
    with patch.object(whatsapp.httpx, "AsyncClient", side_effect=clients), \
            patch("app.services.brand_notifier.notify", notify):
        counts = run(whatsapp.check_numbers(db))
    return counts, notify


def _health(db):
    return run(db[CHANNEL_ACCOUNTS].find_one({"external_account_id": "pn-1"}))["health"]


def test_working_number_is_saved_ok_and_nobody_is_told():
    db = run(_db())
    counts, notify = _check(db, _resp(GOOD))
    assert counts["ok"] == 1 and counts["notified"] == 0
    assert _health(db)["ok"] is True
    notify.assert_not_called()


def test_dead_token_is_saved_broken_and_the_owner_is_told_once():
    db = run(_db({"ok": True, "kind": ""}))
    # Both field sets are tried before giving up.
    counts, notify = _check(db, [_resp(DEAD, 400), _resp(DEAD, 400)])
    assert counts["broken"] == 1 and counts["notified"] == 1
    h = _health(db)
    assert h["ok"] is False and h["kind"] == "unreachable" and "Session has expired" in h["detail"]
    args, kw = notify.call_args
    assert args[2] == WS and args[3] == "inbox_channel_problem" and args[1] == "user-1"
    assert "+234 800 000 0000" in kw["title"] and "Reconnect" in kw["message"]

    # The next day it's still broken: saved again, but no second alert.
    counts, notify = _check(db, [_resp(DEAD, 400), _resp(DEAD, 400)])
    assert counts["broken"] == 1 and counts["notified"] == 0
    notify.assert_not_called()
    assert _health(db)["since"] == h["since"]


def test_meta_busy_or_down_is_never_reported_as_broken():
    db = run(_db({"ok": True, "kind": ""}))
    counts, notify = _check(db, _resp(BUSY, 500))
    assert counts["unknown"] == 1 and counts["broken"] == 0
    notify.assert_not_called()
    assert _health(db)["ok"] is True          # left as it was

    client = MagicMock()
    client.request = AsyncMock(side_effect=httpx.ConnectTimeout("slow"))
    cm = MagicMock(__aenter__=AsyncMock(return_value=client), __aexit__=AsyncMock(return_value=False))
    with patch.object(whatsapp.httpx, "AsyncClient", return_value=cm), \
            patch("app.services.brand_notifier.notify", AsyncMock()) as n:
        counts = run(whatsapp.check_numbers(db))
    assert counts["unknown"] == 1 and _health(db)["ok"] is True
    n.assert_not_called()


def test_meta_flagging_the_number_is_a_problem_too():
    db = run(_db())
    counts, notify = _check(db, _resp({**GOOD, "status": "RESTRICTED"}))
    h = _health(db)
    assert h["kind"] == "meta_problem" and "restricted" in h["text"]
    assert counts["notified"] == 1


def test_a_number_that_works_again_is_recovered():
    db = run(_db({"ok": False, "kind": "unreachable", "text": "x", "since": None}))
    counts, notify = _check(db, _resp(GOOD))
    assert counts["recovered"] == 1 and _health(db)["ok"] is True
    notify.assert_not_called()


def test_opening_the_status_window_clears_the_warning_straight_away():
    db = run(_db({"ok": False, "kind": "unreachable", "text": "x"}))
    with patch.object(whatsapp.httpx, "AsyncClient", side_effect=[_client(_resp(GOOD))]):
        out = run(whatsapp.number_status(db, WS))
    assert out[0]["needs_reconnect"] is False and _health(db)["ok"] is True


def test_status_window_says_when_meta_did_not_answer_instead_of_saying_reconnect():
    db = run(_db({"ok": True, "kind": ""}))
    with patch.object(whatsapp.httpx, "AsyncClient", side_effect=[_client(_resp(BUSY, 500))]):
        out = run(whatsapp.number_status(db, WS))
    assert out[0]["needs_reconnect"] is False
    assert out[0]["status"][0]["level"] == "warn"
    assert _health(db)["ok"] is True


def test_transient_codes_are_recognised():
    assert whatsapp.WhatsAppConnectError("x", code=130429).transient
    assert whatsapp.WhatsAppConnectError("x", status=503).transient
    assert not whatsapp.WhatsAppConnectError("x", status=400, code=190).transient


def test_channel_problem_always_reaches_the_owner():
    from app.services import brand_notifier
    assert "inbox_channel_problem" in brand_notifier._ALWAYS_EVENTS


def test_scheduled_daily():
    import inspect
    from app.services import notification_scheduler
    src = inspect.getsource(notification_scheduler.start_notification_scheduler)
    assert "_job_whatsapp_number_health" in src
