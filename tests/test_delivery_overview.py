"""The admin money overview: Uri's Chowdeck wallet, the delivery margin (fees in vs rider cost) and the
2% commission income, read across every business from the payment records and rider jobs."""
import asyncio

from mongomock_motor import AsyncMongoMockClient

from app.agents.delivery import overview
from app.agents.delivery.models import JOBS
from app.agents.orders.models import PAYMENTS


def run(c):
    return asyncio.get_event_loop().run_until_complete(c)


class FakeRelay:
    def __init__(self, wallet):
        self._wallet = wallet

    async def wallet_balance(self):
        return self._wallet


async def _seed(db):
    # two paid orders: one with delivery routed to Uri, one pickup (no delivery)
    await db[PAYMENTS].insert_many([
        {"business_id": "b1", "status": "paid", "source": "provider",
         "online": {"fee_taken": 10_000, "delivery_taken": 200_000}},
        {"business_id": "b2", "status": "paid", "source": "provider",
         "online": {"fee_taken": 5_000}},
        {"business_id": "b1", "status": "open", "source": "provider",      # not paid: ignored
         "online": {"fee_taken": 999, "delivery_taken": 999}},
    ])
    await db[JOBS].insert_many([
        {"_id": "j1", "business_id": "b1", "status": "preparing", "chowdeck_reference": "CD-1", "chowdeck_amount": 180_000},
        {"_id": "j2", "business_id": "b1", "status": "failed", "chowdeck_amount": 180_000},   # failed: no rider cost
    ])


def test_overview_sums_commission_delivery_and_rider_cost():
    db = AsyncMongoMockClient()["ov"]
    run(_seed(db))
    out = run(overview.admin_overview(db, FakeRelay(4_000_000)))
    assert out["chowdeck_wallet"] == 4_000_000
    assert out["commission"] == 15_000                      # 10,000 + 5,000, paid only
    assert out["delivery"]["collected"] == 200_000
    assert out["delivery"]["rider_cost"] == 180_000         # the failed job is not counted
    assert out["delivery"]["margin"] == 20_000
    assert out["delivery"]["deliveries"] == 1 and out["delivery"]["riders_booked"] == 1


def test_a_broken_wallet_read_does_not_break_the_page():
    class Broken(FakeRelay):
        async def wallet_balance(self):
            raise RuntimeError("chowdeck down")

    db = AsyncMongoMockClient()["ov2"]
    run(_seed(db))
    out = run(overview.admin_overview(db, Broken(0)))
    assert out["chowdeck_wallet"] is None                   # unknown, not an error
    assert out["commission"] == 15_000


def test_no_relay_reads_wallet_as_unknown():
    db = AsyncMongoMockClient()["ov3"]
    run(_seed(db))
    out = run(overview.admin_overview(db, None))
    assert out["chowdeck_wallet"] is None
