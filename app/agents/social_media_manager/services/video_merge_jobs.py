"""
A video job's merge, run in the background and recorded on the job, so the page can ask how it is going.

The merge used to run inside the web request. With many clips and a logo it could outlast the load balancer, which
cut the request off; the browser's retry then started the whole merge again and hit the same limit. Now the page
starts the merge, gets an answer at once, and reads the job's `merge` record until it is done or failed.

The record lives on the job in Mongo, not in this process, because the server runs several workers: the worker that
answers "how is it going?" is often not the one doing the merge.
"""
import asyncio
import subprocess
import time
import uuid
from typing import Any, Awaitable, Callable, Dict, Optional, Set

from . import video_generation_service as vgs
from .video_merge_service import VideoMergeError

# Longer than any real merge. A record still "running" after this was cut off (a deploy or a worker restart killed
# the worker doing it), so it reads as failed and can be started again.
STALE_AFTER_SECONDS = 15 * 60

# Background merges still running in this worker. asyncio keeps only a weak reference to a task, so one with no
# other reference can be collected before it finishes.
TASKS: Set["asyncio.Task[Any]"] = set()

_STOPPED = "The merge stopped before it finished. Please try again."


def error_message(e: BaseException) -> str:
    """What to tell the person about a failed merge: the reason when it is worth knowing, never ffmpeg's own output."""
    if isinstance(e, VideoMergeError):
        return f"The video could not be merged: {e}. Please try again."
    if isinstance(e, subprocess.CalledProcessError):
        return "The video could not be merged (the video tool failed). Please try again."
    return "The video could not be merged. Please try again."


def view(job: Optional[Dict[str, Any]], now: Optional[float] = None) -> Dict[str, Any]:
    """The job's merge as the page sees it: status none | running | done | failed, the video when done, why when not."""
    merge = (job or {}).get("merge") or {}
    status = merge.get("status") or "none"
    error = merge.get("error")
    if status == "running" and _stale(merge, now):
        status, error = "failed", _STOPPED
    return {
        "status": status,
        "merged_video_url": merge.get("url") if status == "done" else None,
        "error": error if status == "failed" else None,
        "use_logo": bool(merge.get("use_logo", True)),
    }


def _stale(merge: Dict[str, Any], now: Optional[float] = None) -> bool:
    return float(merge.get("started_ts") or 0) < (now or time.time()) - STALE_AFTER_SECONDS


async def claim(job_id: str, use_logo: bool) -> Optional[str]:
    """Mark the merge as running and return this run's id, unless one is already running (then None)."""
    now = time.time()
    run_id = uuid.uuid4().hex
    result = await vgs._jobs_collection().update_one(
        {"job_id": job_id, "$or": [{"merge.status": {"$ne": "running"}},
                                   {"merge.started_ts": {"$lt": now - STALE_AFTER_SECONDS}}]},
        {"$set": {"merge": {"status": "running", "run_id": run_id, "use_logo": use_logo, "started_ts": now,
                            "url": None, "error": None}}},
    )
    return run_id if result.modified_count else None


async def finish(job_id: str, run_id: str, url: str) -> None:
    """Record the merged video, if this run is still the job's current one."""
    await vgs._jobs_collection().update_one(
        {"job_id": job_id, "merge.run_id": run_id},
        {"$set": {"merge.status": "done", "merge.url": url, "merge.error": None}},
    )


async def fail(job_id: str, run_id: str, e: BaseException) -> None:
    """Record why the merge failed, if this run is still the job's current one."""
    await vgs._jobs_collection().update_one(
        {"job_id": job_id, "merge.run_id": run_id},
        {"$set": {"merge.status": "failed", "merge.error": error_message(e)}},
    )


def run_in_background(job_id: str, run_id: str, merge: Callable[[], Awaitable[str]]) -> None:
    """Run the merge after the request has answered, and record how it ended."""
    async def go() -> None:
        try:
            url = await merge()
        except BaseException as e:  # noqa: BLE001 — whatever happens, the record must not stay "running"
            detail = ""
            if isinstance(e, subprocess.CalledProcessError):
                detail = " | ffmpeg: " + (e.stderr or b"").decode(errors="replace")[-600:]
            print(f"[VideoMerge] job {job_id}: {type(e).__name__}: {e}{detail}", flush=True)
            await fail(job_id, run_id, e)
            if isinstance(e, asyncio.CancelledError):
                raise
            return
        await finish(job_id, run_id, url)

    task = asyncio.get_running_loop().create_task(go())
    TASKS.add(task)
    task.add_done_callback(TASKS.discard)
