"""
A scene that failed can be made again on its own: only that scene is charged and sent to the video model, the
scenes that worked are left alone, and the new clip takes the failed one's place in the video.
In-memory MongoDB; the video model is faked.
"""
import asyncio
import json

import pytest
from fastapi import BackgroundTasks, HTTPException

from app.agents.social_media_manager.routers import complete_social_manager as R
from app.agents.social_media_manager.services import video_generation_billing as billing
from app.agents.social_media_manager.services import video_generation_service as vgs

mongomock_motor = pytest.importorskip("mongomock_motor")

TOKEN = {"claims": {"userId": "u1"}}
STORYBOARD = {"scenes": [
    {"scene_number": 1, "duration_seconds": 5, "video_prompt": "one", "dialogue": "Line one,", "frame_image_url": "f1"},
    {"scene_number": 2, "duration_seconds": 5, "video_prompt": "two", "dialogue": "line two.", "frame_image_url": "f2"},
    {"scene_number": 3, "duration_seconds": 5, "video_prompt": "three", "frame_image_url": "f3"},
]}


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _clip(n, ok=True):
    base = {"scene_number": n, "duration_seconds": 5, "video_prompt": f"p{n}", "outcome": "quick_video"}
    if ok:
        return {**base, "video_url": f"https://v/{n}.mp4", "routed_model": "m"}
    return {**base, "video_url": None, "error": "the model said no"}


@pytest.fixture
def world(monkeypatch):
    col = mongomock_motor.AsyncMongoMockClient()["scene_retry"]["video_generation_jobs"]
    made, charged, settled = [], [], []

    async def fake_generate(scene, model, voice, job_id, notes=None):
        made.append(scene)
        if made_result.get("error"):
            raise RuntimeError(made_result["error"])
        return f"https://v/new-{scene['scene_number']}.mp4", 1.0

    async def fake_start(user_id, storyboard, outcome, avatar_voice="", key=None, **kw):
        if charge.get("declined"):
            raise billing.BillingDeclined("This video needs 1 credit, but you have 0. Top up to continue.",
                                          {"credits_required": 1, "credits_remaining": 0, "upgrade_url": "/pricing"})
        charged.append(storyboard)
        return {"job_id": "CHILD1", "existing": False, "billing": {"mode": "on", "credits_charged": 1}}

    async def fake_settle(job_id, job=None, **kw):
        settled.append(job_id)

    made_result, charge = {}, {}
    monkeypatch.setattr(vgs, "_jobs_collection", lambda: col)
    monkeypatch.setattr(vgs.VideoGenerationService, "_generate_scene_with_retry", staticmethod(fake_generate))
    monkeypatch.setattr(billing, "start", fake_start)
    monkeypatch.setattr(billing, "settle", fake_settle)
    return type("World", (), {"col": col, "made": made, "charged": charged, "settled": settled,
                              "result": made_result, "charge": charge})


async def _parent(world, status="complete", clips=None, owner="u1"):
    await world.col.insert_one({
        "job_id": "P1", "status": status, "user_id": owner, "outcome": "quick_video", "total_scenes": 3,
        "dispatch_done": True,
        "clips": clips if clips is not None else [_clip(1), _clip(2, ok=False), _clip(3)],
        "resume": {"storyboard": STORYBOARD, "outcome": "quick_video", "avatar_voice": "Sarah"},
    })
    return await world.col.find_one({"job_id": "P1"}, {"_id": 0})


async def _retry(world, parent, n=2):
    tasks = BackgroundTasks()
    started = await vgs.VideoGenerationService.retry_failed_scene(parent, n, "u1", "key-1", tasks)
    for t in tasks.tasks:
        await t.func(*t.args, **t.kwargs)
    return started, await world.col.find_one({"job_id": "P1"})


def test_only_the_failed_scene_is_made_and_it_takes_the_failed_ones_place(world):
    async def scenario():
        started, job = await _retry(world, await _parent(world))
        return started, job

    started, job = run(scenario())
    assert started["job_id"] == "CHILD1"
    assert [sc["scene_number"] for sc in world.made] == [2]                      # one clip made, not three
    assert [sc["scene_number"] for sc in world.charged[0]["scenes"]] == [2]       # and one scene charged
    assert [c["scene_number"] for c in job["clips"]] == [1, 2, 3]                 # order kept
    two = job["clips"][1]
    assert two["video_url"] == "https://v/new-2.mp4" and two["retried"] and not two.get("retrying")
    assert two.get("error") is None
    assert job["clips"][0]["video_url"] == "https://v/1.mp4" and job["clips"][2]["video_url"] == "https://v/3.mp4"


def test_the_redone_scene_carries_on_from_the_line_before_it(world):
    async def scenario():
        await _retry(world, await _parent(world))

    run(scenario())
    assert world.made[0]["previous_line"] == "Line one,"


def test_a_scene_that_fails_again_shows_the_new_reason_and_can_be_tried_once_more(world):
    world.result["error"] = "still broken"

    async def scenario():
        _, job = await _retry(world, await _parent(world))
        again = await world.col.find_one({"job_id": "P1"}, {"_id": 0})
        return job, again

    job, again = run(scenario())
    two = job["clips"][1]
    assert not two.get("video_url") and not two.get("retrying") and "still broken" in two["error"]
    assert "CHILD1" in world.settled                                       # the one scene's credits are settled
    world.result.clear()
    assert run(vgs.VideoGenerationService.retry_failed_scene(again, 2, "u1", None, BackgroundTasks()))


def test_a_video_that_failed_outright_is_complete_once_its_last_scene_is_made(world):
    async def scenario():
        parent = await _parent(world, status="failed", clips=[_clip(1), _clip(2, ok=False), _clip(3)])
        _, job = await _retry(world, parent)
        return job

    assert run(scenario())["status"] == "complete"


@pytest.mark.parametrize("scene, status, clips, why", [
    (1, "complete", None, "not one that failed"),                             # it worked
    (9, "complete", None, "made before"),                                     # not a scene of this video
    (2, "generating", None, "Wait for the video"),                            # still going
    (2, "complete", [{"scene_number": 1, "video_url": "u"}, {**_clip(2, ok=False), "retrying": True}, _clip(3)],
     "already being made"),
    (2, "complete", [_clip(1), {**_clip(2, ok=False), "pending": True}, _clip(3)], "not one that failed"),
])
def test_only_a_failed_scene_of_a_finished_video_can_be_redone(world, scene, status, clips, why):
    async def scenario():
        parent = await _parent(world, status=status, clips=clips)
        return await vgs.VideoGenerationService.retry_failed_scene(parent, scene, "u1", None, BackgroundTasks())

    with pytest.raises(ValueError) as err:
        run(scenario())
    assert why in str(err.value) and world.charged == []


def test_a_customer_who_cannot_pay_is_not_charged_and_can_try_again_later(world):
    world.charge["declined"] = True

    async def scenario():
        parent = await _parent(world)
        with pytest.raises(billing.BillingDeclined):
            await vgs.VideoGenerationService.retry_failed_scene(parent, 2, "u1", None, BackgroundTasks())
        return await world.col.find_one({"job_id": "P1"}, {"_id": 0})

    job = run(scenario())
    assert not job["clips"][1].get("retrying") and world.made == []


def test_two_clicks_do_not_start_two_copies(world):
    async def scenario():
        parent = await _parent(world)
        await vgs.VideoGenerationService.retry_failed_scene(parent, 2, "u1", "k", BackgroundTasks())
        stale = parent                                             # a second click on the same, older page
        with pytest.raises(ValueError):
            await vgs.VideoGenerationService.retry_failed_scene(stale, 2, "u1", "k", BackgroundTasks())

    run(scenario())
    assert len(world.charged) == 1


# ── the endpoint ─────────────────────────────────────────────────────────────

def _call(world, owner="u1", n=2, **kw):
    async def scenario():
        await _parent(world, owner=owner, **kw)
        return await R.retry_video_scene("P1", R.RetrySceneRequest(scene_number=n), BackgroundTasks(), TOKEN, "k")

    return run(scenario())


def test_the_endpoint_starts_the_scene_and_says_which_one(world):
    out = _call(world)
    data = out["responseData"] if isinstance(out, dict) else out
    assert data["job_id"] == "CHILD1" and data["scene_number"] == 2


def test_someone_elses_video_is_a_404(world):
    with pytest.raises(HTTPException) as err:
        _call(world, owner="someone-else")
    assert err.value.status_code == 404


def test_a_scene_that_cannot_be_redone_is_a_409_with_the_reason(world):
    with pytest.raises(HTTPException) as err:
        _call(world, n=1)
    assert err.value.status_code == 409 and "not one that failed" in err.value.detail


def test_a_customer_who_cannot_pay_gets_a_402_with_the_numbers(world):
    world.charge["declined"] = True
    out = _call(world)
    assert out.status_code == 402
    assert json.loads(out.body)["responseData"]["credits_required"] == 1
