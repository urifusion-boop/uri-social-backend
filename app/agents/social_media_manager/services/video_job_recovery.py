"""
Keeps video generation alive across deploys.

A video job runs inside one server process, and a deploy replaces that process. Its clips are
rendered (and billed) by fal, which carries on regardless, so the work must be picked up rather
than lost: each process keeps a short lease on the jobs it is running, and any process takes over
a job whose lease has run out, reconnecting to the fal requests already recorded on it.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timedelta
from typing import List, Optional

from pymongo import ReturnDocument

LEASE_SECONDS = 180   # well above the beat, so a briefly busy process is never taken for a dead one
BEAT_SECONDS = 20
MAX_RESUMES = 5       # a job that keeps taking its process down must not be restarted for ever
GIVEN_UP_MESSAGE = "This was interrupted before it finished. Your credits for the unfinished part were returned."

_held: Counter = Counter()   # job_id -> what in this process is working on it (the job loop, late-clip watchers)
_tasks: set = set()
_loop_task: Optional[asyncio.Task] = None


def acquire(job_id: str) -> None:
    _held[job_id] += 1


def release(job_id: str) -> None:
    _held[job_id] -= 1
    if _held[job_id] <= 0:
        del _held[job_id]


def reset() -> None:
    _held.clear()


def lease_from(now: Optional[datetime] = None) -> datetime:
    return (now or datetime.utcnow()) + timedelta(seconds=LEASE_SECONDS)


def _jobs():
    from app.agents.social_media_manager.services import video_generation_service as vgs
    return vgs._jobs_collection()


async def beat(now: Optional[datetime] = None) -> None:
    if _held:
        await _jobs().update_many({"job_id": {"$in": list(_held)}}, {"$set": {"lease_until": lease_from(now)}})


async def claim(now: Optional[datetime] = None) -> Optional[dict]:
    """Take one job whose process stopped renewing its lease. Atomic: only one process gets it."""
    now = now or datetime.utcnow()
    return await _jobs().find_one_and_update(
        {"status": {"$in": ["queued", "generating"]}, "resume": {"$exists": True}, "lease_until": {"$lt": now}},
        {"$set": {"lease_until": lease_from(now)}, "$inc": {"resumes": 1}},
        return_document=ReturnDocument.AFTER,
    )


async def _give_up(job: dict) -> None:
    from app.agents.social_media_manager.services import video_generation_billing as billing

    clips = [{**c, "pending": False} for c in job.get("clips") or []]
    await _jobs().update_one({"job_id": job["job_id"]},
                             {"$set": {"status": "failed", "error": GIVEN_UP_MESSAGE, "clips": clips}})
    await billing.settle(job["job_id"])


async def recover_once(now: Optional[datetime] = None) -> List[asyncio.Task]:
    """Take over every dead job. Returns the tasks started, one per job."""
    from app.agents.social_media_manager.services.video_generation_service import VideoGenerationService

    started = []
    while True:
        job = await claim(now)
        if job is None:
            return started
        job_id = job["job_id"]
        if job.get("resumes", 0) > MAX_RESUMES:
            print(f"[VideoRecovery] job {job_id} interrupted {MAX_RESUMES} times; giving up", flush=True)
            await _give_up(job)
            continue
        print(f"[VideoRecovery] job {job_id} was interrupted; picking it up (resume {job.get('resumes')})", flush=True)
        task = asyncio.create_task(VideoGenerationService.resume_job(job))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
        started.append(task)


async def _loop() -> None:
    while True:
        try:
            await beat()
            await recover_once()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[VideoRecovery] check failed: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(BEAT_SECONDS)


def start() -> None:
    """Start this process's heartbeat and recovery check. Safe to call more than once. Not stopped on
    shutdown on purpose: jobs still running while the server drains must keep their lease."""
    global _loop_task
    if _loop_task is None or _loop_task.done():
        _loop_task = asyncio.ensure_future(_loop())
