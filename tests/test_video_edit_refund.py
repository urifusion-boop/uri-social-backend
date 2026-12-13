"""
A failed video edit on prod kept the customer's 4 credits (job bf03eabe, 10 Dec 2026). The job's
status was written and read straight back; prod reads from replicas, the read still said
"processing", and the refund was skipped. The refund now claims the job in one write.
"""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app.services import VideoBillingService as V


class LaggingJobs:
    """Writes go to the primary; plain reads answer from a replica that never caught up."""

    def __init__(self, *docs):
        self.docs = [dict(d) for d in docs]
        self.replica = [dict(d, status="processing") for d in docs]

    def _find(self, docs, flt):
        return [d for d in docs if all(
            d.get(k) is not None and d[k] >= v["$gte"] if isinstance(v, dict) else d.get(k) == v
            for k, v in flt.items())]

    async def find_one(self, flt, *a):
        return next((dict(d) for d in self._find(self.replica, flt)), None)

    async def find_one_and_update(self, flt, upd, **kw):
        hit = next(iter(self._find(self.docs, flt)), None)
        if hit is None:
            return None
        before = dict(hit)
        hit.update(upd["$set"])
        return before

    async def update_one(self, flt, upd):
        for d in self._find(self.docs, flt)[:1]:
            d.update(upd["$set"])

    def find(self, flt, *a):
        docs = [dict(d) for d in self._find(self.docs, flt)]

        class C:
            async def to_list(self, length=None):
                return docs[:length]
        return C()


def job(**over):
    return {"job_id": "j1", "user_id": "u1", "status": "failed", "billing_status": "charged", "completed_at": None,
            "billing_credits_charged": 4, "billing_is_trial": False, "billing_duration_seconds": 9.0,
            "billing_billable_minutes": 1,
            "created_at": "2026-12-11T09:30:00.123456", **over}


@pytest.fixture
def wallets():
    with patch.object(V.credit_service, "refund_credit", new=AsyncMock(return_value=True)) as paid, \
         patch.object(V.trial_service, "refund_trial_credit", new=AsyncMock(return_value=True)) as trial:
        yield paid, trial


def _go(jobs, times=1):
    async def run():
        return await asyncio.gather(*[V.refund_if_production_failed({"video_production_jobs": jobs}, "j1")
                                      for _ in range(times)])
    return asyncio.run(run())


def test_refunded_even_when_the_replica_still_says_processing(wallets):
    jobs = LaggingJobs(job())
    assert asyncio.run(jobs.find_one({"job_id": "j1"}))["status"] == "processing"
    assert _go(jobs) == [True]
    wallets[0].assert_awaited_once_with(user_id="u1", campaign_id="j1", reason="refund", amount=4)
    assert jobs.docs[0]["billing_status"] == "refunded"


def test_refunded_once_however_many_callers(wallets):
    assert sum(_go(LaggingJobs(job()), times=5)) == 1
    assert wallets[0].await_count == 1


def test_trial_credits_go_back_to_the_trial(wallets):
    _go(LaggingJobs(job(billing_is_trial=True)))
    wallets[0].assert_not_awaited()
    wallets[1].assert_awaited_once()


@pytest.mark.parametrize("over", [
    {"status": "ready"}, {"status": "processing"}, {"status": "awaiting_review"}, {"billing_status": "refunded"},
    {"completed_at": "2026-12-10T10:00:00"},  # delivered, then a later adjustment failed
])
def test_nothing_returned_when_nothing_is_owed(wallets, over):
    assert _go(LaggingJobs(job(**over))) == [False]
    wallets[0].assert_not_awaited()


@pytest.mark.parametrize("failure", [{"return_value": False}, {"side_effect": RuntimeError("db down")}])
def test_a_refund_that_does_not_go_through_is_recorded_not_called_refunded(failure):
    jobs = LaggingJobs(job())
    with patch.object(V.credit_service, "refund_credit", new=AsyncMock(**failure)):
        assert _go(jobs) == [False]
    assert jobs.docs[0]["billing_status"] == "refund_failed"


def test_the_sweep_returns_what_was_missed_and_only_that(wallets):
    jobs = LaggingJobs(job(), job(job_id="j2"), job(job_id="j3", status="ready"), job(job_id="j4", billing_status="refunded"))
    assert asyncio.run(V.refund_missed_production_failures({"video_production_jobs": jobs})) == 2
    assert sorted(c.kwargs["campaign_id"] for c in wallets[0].await_args_list) == ["j1", "j2"]


def test_the_sweep_never_refunds_edits_from_before_it_was_released(wallets):
    before = "2026-12-10T10:02:17.482913"      # stored as datetime.utcnow().isoformat()
    jobs = LaggingJobs(job(created_at=before), job(job_id="j2", created_at=None))
    assert asyncio.run(V.refund_missed_production_failures({"video_production_jobs": jobs})) == 0
    wallets[0].assert_not_awaited()
    wallets[1].assert_not_awaited()
    assert [d["billing_status"] for d in jobs.docs] == ["charged", "charged"]


def test_a_failed_render_after_review_is_refunded(wallets):
    from fastapi import BackgroundTasks
    from app.agents.social_media_manager.routers import complete_social_manager as R
    from app.agents.social_media_manager.services import video_production_service as P
    jobs = LaggingJobs(job(status="awaiting_review"))
    jobs.replica = jobs.docs  # the review step reads normally

    class DB(dict):
        video_production_jobs = jobs

    async def failing_render(job_id, db):
        await jobs.update_one({"job_id": job_id}, {"$set": {"status": "failed"}})

    async def run():
        tasks = BackgroundTasks()
        with patch.object(R, "_get_user_id", return_value="u1"), patch.object(P, "run_render_phase", new=failing_render):
            await R.start_produce_video_render("j1", tasks, {}, DB(video_production_jobs=jobs), {})
            await tasks()
    asyncio.run(run())
    wallets[0].assert_awaited_once()
    assert jobs.docs[0]["billing_status"] == "refunded"


def test_the_sweep_matches_jobs_as_they_are_really_stored(wallets):
    """Mongo only compares like with like: a date limit would never match these text dates."""
    mongomock_motor = pytest.importorskip("mongomock_motor")

    async def run():
        db = mongomock_motor.AsyncMongoMockClient()["t"]
        await db["video_production_jobs"].insert_many([job(), job(job_id="old", created_at="2026-12-10T10:02:17.482913")])
        done = await V.refund_missed_production_failures(db)
        return done, {d["job_id"]: d["billing_status"] async for d in db["video_production_jobs"].find({})}
    assert asyncio.run(run()) == (1, {"j1": "refunded", "old": "charged"})
