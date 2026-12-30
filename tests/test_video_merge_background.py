"""
The merge runs in the background, not inside the web request: a long merge (many clips, a logo) used to outlast the
load balancer, which cut the request off, and the browser's one retry started the whole merge again. Now the page
starts the merge, gets an answer at once, and asks how it is going until it is done or has failed with a reason.
"""
import asyncio
import subprocess
import time

import pytest
from fastapi import HTTPException

from app.agents.social_media_manager.routers import complete_social_manager as R
from app.agents.social_media_manager.services import video_generation_service as vgs
from app.agents.social_media_manager.services import video_merge_jobs as mj
from app.agents.social_media_manager.services import video_merge_service as vms

mongomock_motor = pytest.importorskip("mongomock_motor")

TOKEN = {"claims": {"userId": "u1"}}
CTX = {"user_id": "u1", "brand_id": "b1"}


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def _settle():
    """Let the background merges finish."""
    if mj.TASKS:
        _run(asyncio.gather(*list(mj.TASKS), return_exceptions=True))


@pytest.fixture
def jobs(monkeypatch):
    col = mongomock_motor.AsyncMongoMockClient()["video_merge"]["video_generation_jobs"]
    monkeypatch.setattr(vgs, "_jobs_collection", lambda: col)

    async def no_logo(ctx, db):
        return {}
    monkeypatch.setattr(R, "_video_brand_context", no_logo)

    def add(**extra):
        doc = {"job_id": "J1", "user_id": "u1", "status": "complete",
               "clips": [{"scene_number": 1, "video_url": "c1", "text_overlay": "Hi"},
                         {"scene_number": 2, "video_url": None, "error": "failed"},
                         {"scene_number": 3, "video_url": "c3", "text_overlay": None}]}
        doc.update(extra)
        _run(col.insert_one(doc))
    col.add = add
    return col


class _Calls(list):
    outcome: dict


@pytest.fixture
def merges(monkeypatch):
    calls = _Calls()
    outcome = {"result": "https://cdn/merged.mp4"}

    async def merge(urls, texts=None, logo=None):
        calls.append({"urls": urls, "texts": texts, "logo": logo})
        while outcome.get("hold"):
            await asyncio.sleep(0)
        result = outcome["result"]
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(vms.VideoMergeService, "merge_clips", staticmethod(merge))
    calls.outcome = outcome
    return calls


def _start(use_logo=True):
    res = _run(R.start_video_merge("J1", TOKEN, None, CTX, R.MergeVideoRequest(use_logo=use_logo)))
    return res["responseData"]


def _status():
    return _run(R.video_merge_status("J1", TOKEN))["responseData"]


def test_starting_answers_at_once_and_the_merge_finishes_in_the_background(jobs, merges):
    jobs.add()
    started = _start()
    assert started["status"] == "running" and started["merged_video_url"] is None
    _settle()
    done = _status()
    assert done == {"status": "done", "merged_video_url": "https://cdn/merged.mp4", "error": None, "use_logo": True}
    assert merges[0]["urls"] == ["c1", "c3"] and merges[0]["texts"] == ["Hi", None]   # only the clips that exist


def test_asking_again_while_it_runs_does_not_start_a_second_merge(jobs, merges):
    jobs.add()
    merges.outcome["hold"] = True                              # the merge is still going
    _start()
    again = _start()
    assert again["status"] == "running" and _status()["status"] == "running"
    merges.outcome["hold"] = False
    _settle()
    assert len(merges) == 1


def test_a_finished_merge_is_handed_back_without_merging_again(jobs, merges):
    jobs.add()
    _start()
    _settle()
    again = _start()
    assert again["status"] == "done" and again["merged_video_url"] == "https://cdn/merged.mp4"
    _settle()
    assert len(merges) == 1


def test_switching_the_logo_after_a_merge_makes_a_new_one(jobs, merges):
    jobs.add()
    _start(use_logo=True)
    _settle()
    merges.outcome["result"] = "https://cdn/no-logo.mp4"
    assert _start(use_logo=False)["status"] == "running"
    _settle()
    assert _status()["merged_video_url"] == "https://cdn/no-logo.mp4" and len(merges) == 2


@pytest.mark.parametrize("failure, says", [
    (vms.VideoMergeError("clip 2 could not be downloaded (ConnectError)"), "clip 2 could not be downloaded"),
    (subprocess.CalledProcessError(1, "ffmpeg", stderr=b"Invalid data"), "the video tool failed"),
    (RuntimeError("upload blew up"), "could not be merged"),
])
def test_a_failed_merge_says_why_and_can_be_tried_again(jobs, merges, failure, says):
    jobs.add()
    merges.outcome["result"] = failure
    _start()
    _settle()
    failed = _status()
    assert failed["status"] == "failed" and says in failed["error"] and "Please try again" in failed["error"]
    assert "Traceback" not in failed["error"] and "Invalid data" not in failed["error"]
    merges.outcome["result"] = "https://cdn/merged.mp4"
    assert _start()["status"] == "running"
    _settle()
    assert _status()["status"] == "done"


def test_a_merge_cut_off_by_a_restart_is_reported_as_failed_and_can_be_restarted(jobs, merges):
    long_ago = time.time() - mj.STALE_AFTER_SECONDS - 60
    jobs.add(merge={"status": "running", "run_id": "old", "use_logo": True, "started_ts": long_ago})
    stuck = _status()
    assert stuck["status"] == "failed" and "Please try again" in stuck["error"]
    assert _start()["status"] == "running"
    _settle()
    assert _status()["status"] == "done" and len(merges) == 1


def test_a_stale_run_finishing_late_does_not_overwrite_the_newer_one(jobs, merges):
    jobs.add()
    _start()
    _settle()
    first = _run(jobs.find_one({"job_id": "J1"}))["merge"]["run_id"]
    _run(jobs.update_one({"job_id": "J1"}, {"$set": {"merge": {
        "status": "running", "run_id": "newer", "use_logo": True, "started_ts": time.time()}}}))
    _run(mj.fail("J1", first, RuntimeError("late")))
    _run(mj.finish("J1", first, "https://cdn/old.mp4"))
    assert _status()["status"] == "running"


def test_nothing_started_yet_reads_as_none(jobs, merges):
    jobs.add()
    assert _status()["status"] == "none"


@pytest.mark.parametrize("job, code", [
    ({"user_id": "someone-else"}, 404),
    ({"status": "generating"}, 400),
    ({"clips": [{"scene_number": 1, "video_url": None}]}, 400),
])
def test_a_job_that_cannot_be_merged_is_refused_up_front(jobs, merges, job, code):
    jobs.add(**job)
    with pytest.raises(HTTPException) as e:
        _start()
    assert e.value.status_code == code
    assert merges == []


def test_someone_elses_merge_status_is_not_shown(jobs, merges):
    jobs.add(user_id="someone-else")
    with pytest.raises(HTTPException) as e:
        _status()
    assert e.value.status_code == 404
