"""
A video job runs inside one server process, so a deploy used to kill it mid-scene: the page sat on
"Generating" and the clip fal was rendering (and billing) was lost. These check that another process
picks the job up, reconnects to the fal request by its id, and never sends a paid scene twice.
In-memory MongoDB and a fake fal; no network.
"""
import asyncio
from datetime import datetime, timedelta

import fal_client
import pytest

from app.agents.social_media_manager.services import video_generation_billing as billing
from app.agents.social_media_manager.services import video_generation_service as vgs
from app.agents.social_media_manager.services import video_job_recovery as recovery

mongomock_motor = pytest.importorskip("mongomock_motor")

STORYBOARD = {"scenes": [
    {"scene_number": i, "duration_seconds": 5, "frame_image_url": f"https://img/{i}.png", "video_prompt": f"scene {i}"}
    for i in range(1, 4)
]}
MUCH_LATER = timedelta(seconds=recovery.LEASE_SECONDS + 60)


class Completed:
    error = None


class InProgress:
    pass


class Queued:
    position = 0


class FakeFal:
    """Every submit is a paid render. `states` says what each request id reports."""

    def __init__(self):
        self.submitted, self.reattached, self.states = [], [], {}
        self.default_state = Completed

    async def submit_async(self, model, arguments):
        request_id = f"req-{len(self.submitted) + 1}"
        self.submitted.append((request_id, model, arguments.get("prompt", "")))
        self.states.setdefault(request_id, self.default_state)
        return self._handle(request_id)

    def client(self):
        fal = self

        class Client:
            async def get_handle(self, model, request_id):
                fal.reattached.append(request_id)
                return fal._handle(request_id)

        return Client()

    def _handle(self, request_id):
        fal = self

        class Handle:
            async def status(self, with_logs=False):
                return fal.states[request_id]()

            async def get(self):
                return {"video": {"url": f"{request_id}.mp4"}}

            async def cancel(self):
                return None

        handle = Handle()
        handle.request_id = request_id
        return handle


@pytest.fixture
def world(monkeypatch):
    col = mongomock_motor.AsyncMongoMockClient()["video_recovery"]["video_generation_jobs"]
    fal = FakeFal()
    settled = []

    async def fake_store(result, model, seconds):
        return f"https://store/{result['video']['url']}", 1.0

    async def fake_settle(job_id, job=None, **kw):
        settled.append(job_id)

    async def quiet(*a, **kw):
        return None

    monkeypatch.setattr(vgs, "_jobs_collection", lambda: col)
    monkeypatch.setattr(vgs.VideoGenerationService, "_store_clip", staticmethod(fake_store))
    monkeypatch.setattr(vgs.VideoGenerationService, "_notify_late_clip", staticmethod(quiet))
    monkeypatch.setattr(billing, "settle", fake_settle)
    monkeypatch.setattr(fal_client, "submit_async", fal.submit_async)
    monkeypatch.setattr(fal_client, "AsyncClient", fal.client)
    recovery.reset()
    return type("World", (), {"col": col, "fal": fal, "settled": settled})


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


async def _until(check):
    for _ in range(500):
        if await check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out waiting")


async def _start_and_kill_during_scene_two(world):
    """Scene 1 delivered, scene 2 rendering on fal, then the server process goes away."""
    await vgs.VideoGenerationService.create_job(STORYBOARD, "quick_video", job_id="J1", user_id="u1")
    world.fal.states["req-2"] = InProgress
    task = asyncio.create_task(vgs.VideoGenerationService.run_job_and_settle("J1", STORYBOARD, [], "quick_video"))

    async def scene_two_is_rendering():
        job = await world.col.find_one({"job_id": "J1"})
        return len(job.get("fal_requests") or []) == 2 and bool(job.get("current_scene_status"))

    await _until(scene_two_is_rendering)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    recovery.reset()  # the new process holds nothing


async def _recover(world, now=None):
    tasks = await recovery.recover_once(now=now or datetime.utcnow() + MUCH_LATER)
    await asyncio.gather(*tasks)
    return await world.col.find_one({"job_id": "J1"})


def test_a_restart_reconnects_to_the_render_instead_of_paying_again(world):
    async def scenario():
        await _start_and_kill_during_scene_two(world)
        world.fal.states["req-2"] = Completed
        return await _recover(world)

    job = run(scenario())
    assert world.fal.reattached == ["req-2"]
    assert [p for _, _, p in world.fal.submitted if "scene 1" in p or "scene 2" in p].__len__() == 2
    assert len(world.fal.submitted) == 3  # one paid render per scene, restart or not
    assert job["status"] == "complete"
    assert [c["scene_number"] for c in job["clips"]] == [1, 2, 3]
    assert job["clips"][1]["video_url"] == "https://store/req-2.mp4"


def test_credits_are_not_settled_by_the_dying_process(world):
    async def scenario():
        await _start_and_kill_during_scene_two(world)
        before = list(world.settled)
        world.fal.states["req-2"] = Completed
        await _recover(world)
        return before

    assert run(scenario()) == []
    assert "J1" in world.settled


def test_a_job_that_is_still_alive_is_left_alone(world):
    async def scenario():
        await _start_and_kill_during_scene_two(world)
        return await recovery.recover_once(now=datetime.utcnow())

    assert run(scenario()) == []


def test_only_one_process_takes_over_a_dead_job(world):
    async def scenario():
        await _start_and_kill_during_scene_two(world)
        later = datetime.utcnow() + MUCH_LATER
        return await recovery.claim(later), await recovery.claim(later)

    first, second = run(scenario())
    assert first["job_id"] == "J1" and second is None


def test_the_heartbeat_keeps_a_running_job_from_being_taken(world):
    async def scenario():
        await _start_and_kill_during_scene_two(world)
        later = datetime.utcnow() + MUCH_LATER
        recovery.acquire("J1")
        await recovery.beat(now=later)
        return await recovery.claim(later)

    assert run(scenario()) is None


def test_a_slow_clip_being_watched_is_picked_up_again_without_resubmitting(world):
    async def scenario():
        await vgs.VideoGenerationService.create_job(STORYBOARD, "quick_video", job_id="J1", user_id="u1")
        await world.col.update_one({"job_id": "J1"}, {"$set": {
            "status": "generating", "dispatch_done": True, "lease_until": datetime.utcnow(),
            "resume": {"storyboard": STORYBOARD, "outcome": "quick_video", "avatar_voice": "Sarah"},
            "clips": [
                {"scene_number": 1, "video_url": "https://store/a.mp4"},
                {"scene_number": 2, "video_url": None, "pending": True, "routed_model": "m", "fal_request_id": "slow-1",
                 "actual_seconds": 5},
                {"scene_number": 3, "video_url": "https://store/c.mp4"},
            ]}})
        world.fal.states["slow-1"] = Completed
        await recovery.recover_once(now=datetime.utcnow() + MUCH_LATER)

        async def done():
            return (await world.col.find_one({"job_id": "J1"}))["status"] == "complete"

        await _until(done)
        return await world.col.find_one({"job_id": "J1"})

    job = run(scenario())
    assert world.fal.submitted == [] and world.fal.reattached == ["slow-1"]
    assert job["clips"][1]["video_url"] == "https://store/slow-1.mp4"


def test_a_cancelled_queued_render_is_not_sent_again_after_a_restart(world):
    """It never started on the first model and was cancelled; its fallback is the one rendering."""
    async def scenario():
        route = vgs.OUTCOME_ROUTES["quick_video"]
        one = {"scenes": STORYBOARD["scenes"][:1]}
        await vgs.VideoGenerationService.create_job(one, "quick_video", job_id="J1", user_id="u1")
        await world.col.update_one({"job_id": "J1"}, {"$set": {
            "status": "generating", "lease_until": datetime.utcnow(),
            "resume": {"storyboard": one, "outcome": "quick_video", "avatar_voice": "Sarah"},
            "fal_requests": [
                {"scene_number": 1, "model": route["primary"], "request_id": "cancelled-1", "cancelled": True},
                {"scene_number": 1, "model": route["fallback"], "request_id": "fallback-1"},
            ]}})
        world.fal.states["fallback-1"] = Completed
        return await _recover(world)

    job = run(scenario())
    assert world.fal.submitted == [] and world.fal.reattached == ["fallback-1"]
    assert job["clips"][0]["video_url"] == "https://store/fallback-1.mp4"


def test_a_job_that_keeps_dying_is_given_up_and_the_credits_returned(world):
    async def scenario():
        await _start_and_kill_during_scene_two(world)
        await world.col.update_one({"job_id": "J1"}, {"$set": {"resumes": recovery.MAX_RESUMES}})
        return await _recover(world)

    job = run(scenario())
    assert job["status"] == "failed" and job["error"]
    assert "J1" in world.settled and len(world.fal.submitted) == 2


def test_the_page_never_sees_the_recovery_bookkeeping(world):
    async def scenario():
        await _start_and_kill_during_scene_two(world)
        return await vgs.get_job("J1")

    job = run(scenario())
    assert "resume" not in job and "lease_until" not in job
