"""The Messaging Overview reads real counts, today's money, Jane's share of replies, the
30-day activity series, recent chats and orders, setup and the delivery wallet — all from
what is stored, nothing guessed. Pure data (no OpenAI)."""
from datetime import timedelta

import pytest
from mongomock_motor import AsyncMongoMockClient

from app.agents.catalog.models import utcnow
from bson import ObjectId

from app.agents.inbox import overview
from app.agents.inbox.entities import CONVERSATIONS, IDENTITIES, MESSAGES
from app.agents.orders.models import ORDERS

WS = "ws-overview"
ZINO = ObjectId()  # a contact identity whose name the order never stored


async def _seed(db):
    now = utcnow()
    today, long_ago = now, now - timedelta(days=10)
    convs = [
        {"_id": "c-wait", "workspace_id": WS, "status": "open", "needs_human": True,
         "platform": "instagram", "last_activity_at": now, "created_at": today},
        {"_id": "c-team", "workspace_id": WS, "status": "open", "platform": "whatsapp",
         "team_topics": [{"id": "t1", "title": "Deliver to Enugu?", "status": "with_team",
                          "opened_at": now, "last_at": now}],
         "last_activity_at": now, "created_at": today},
        {"_id": "c-done", "workspace_id": WS, "status": "open", "platform": "facebook",
         "contact_identity_id": str(ZINO),
         "last_activity_at": now, "created_at": now - timedelta(days=5)},
        {"_id": "c-closed", "workspace_id": WS, "status": "closed",
         "last_activity_at": now, "created_at": today},
    ]
    await db[CONVERSATIONS].insert_many(convs)
    await db[IDENTITIES].insert_one({"_id": ZINO, "display_name": "Zino"})
    # replies in the last 7 days: 3 by Jane, 1 by a human → 75% handled
    msgs = [
        {"conversation_id": "c-wait", "direction": "outbound", "actor_id": "uri-agent", "received_at": now, "text": "Hi!"},
        {"conversation_id": "c-done", "direction": "outbound", "actor_id": "uri-agent", "received_at": now, "text": "Sure"},
        {"conversation_id": "c-done", "direction": "outbound", "actor_id": "uri-agent", "received_at": now, "text": "Yes"},
        {"conversation_id": "c-team", "direction": "outbound", "actor_id": "rep-1", "received_at": now, "text": "On it"},
        {"conversation_id": "c-wait", "direction": "inbound", "actor_id": "", "received_at": now, "text": "size 14?"},
    ]
    await db[MESSAGES].insert_many(msgs)
    orders = [
        {"_id": "o-paid-today", "business_id": WS, "source": "onebox", "created_at": today,
         "paid_amount": 2_400_000, "status": "completed", "order_number": "44",
         "customer": {"name": "Tunde"}, "currency": "NGN"},
        # no name stored on this order — it must be resolved from its conversation's identity
        {"_id": "o-draft-today", "business_id": WS, "source": "onebox", "created_at": today,
         "paid_amount": 0, "status": "draft", "order_number": "45",
         "source_ref": "c-done", "customer": {"name": ""}, "currency": "NGN"},
        {"_id": "o-old-paid", "business_id": WS, "source": "onebox", "created_at": long_ago,
         "paid_amount": 1_000_000, "status": "completed", "order_number": "40", "currency": "NGN"},
        {"_id": "o-test", "business_id": WS, "source": "onebox", "created_at": today,
         "paid_amount": 9_999, "status": "completed", "test": True, "order_number": "T", "currency": "NGN"},
    ]
    await db[ORDERS].insert_many(orders)


@pytest.mark.asyncio
async def test_overview_counts_today_and_handled():
    db = AsyncMongoMockClient()["ov"]
    await _seed(db)
    r = await overview.overview(db, WS)

    assert r["counts"]["waiting"] == 1
    assert r["counts"]["team"] == 1
    assert r["counts"]["open"] == 3            # the closed one is left out
    assert r["today"]["orders"] == 2           # both of today's onebox orders, test excluded
    assert r["today"]["money_in"] == 2_400_000  # only the paid one, net of refunds, in kobo
    assert r["jane_handled_pct"] == 75          # 3 of 4 replies were Jane's


@pytest.mark.asyncio
async def test_overview_activity_series_and_lists():
    db = AsyncMongoMockClient()["ov"]
    await _seed(db)
    r = await overview.overview(db, WS)

    act = r["activity"]
    assert len(act["days"]) == 30 == len(act["orders"]) == len(act["revenue"]) == len(act["conversations"])
    assert sum(act["revenue"]) == 2_400_000 + 1_000_000   # both paid orders in the window, test excluded
    assert sum(act["orders"]) == 3                         # 2 today + 1 ten days ago (test excluded)

    assert len(r["recent_conversations"]) == 3             # open ones only
    tags = {c["tag"] for c in r["recent_conversations"]}
    assert "waiting" in tags and "team" in tags
    assert r["recent_orders"][0]["number"]                 # newest first, carries its number
    by_num = {o["number"]: o for o in r["recent_orders"]}
    assert by_num["44"]["customer"] == "Tunde"             # name stored on the order
    assert by_num["45"]["customer"] == "Zino"              # name resolved from the conversation's identity
    assert r["wallet"]["low"] is True                      # empty balance is flagged low
    assert r["setup"]["total"] >= 1                        # the Jane-ready checklist came through


@pytest.mark.asyncio
async def test_overview_handles_an_empty_workspace():
    db = AsyncMongoMockClient()["ov"]
    r = await overview.overview(db, "nobody")
    assert r["counts"] == {"open": 0, "waiting": 0, "team": 0, "compliance": 0}
    assert r["today"] == {"orders": 0, "money_in": 0}
    assert r["jane_handled_pct"] is None
    assert r["recent_conversations"] == [] and r["recent_orders"] == []
    # a workspace with no plan is flagged so the overview can show a subscribe banner
    assert r["subscription"]["active"] is False and r["subscription"]["status"] == "none"
    assert r["subscription"]["message"]
