"""Run one image test on GPT and/or Seedream, save it, and keep the tally of which looked better."""
from __future__ import annotations

import asyncio
import base64
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from app.core import image_engine, image_twin, seedream
from app.core.config import settings

COLLECTION = "image_lab_runs"
ENGINES = ("gpt", "seedream")
SIZES = ("1024x1024", "1024x1536", "1536x1024")
MAX_REFERENCES = 4
MAX_REFERENCE_BYTES = 8 * 1024 * 1024
MAX_PROMPT = 8000
VERDICTS = ("gpt", "seedream", "same")
# OpenAI's image prices, per million tokens (Dec 2026): text in, image in, image out.
GPT_PRICES = {"text_in": 5.0, "image_in": 8.0, "image_out": 30.0}


class LabError(Exception):
    """A problem with the request itself (shown to the admin as is)."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def gpt_cost(usage: Optional[dict]) -> Optional[float]:
    """Dollars for one GPT picture from the usage OpenAI reports; None when it reports none."""
    if not usage:
        return None
    details = usage.get("input_tokens_details") or {}
    text_in = (details.get("text_tokens", 0) if details else usage.get("input_tokens", 0)) or 0
    image_in = details.get("image_tokens", 0) or 0
    image_out = usage.get("output_tokens", 0) or 0
    return round((text_in * GPT_PRICES["text_in"] + image_in * GPT_PRICES["image_in"]
                  + image_out * GPT_PRICES["image_out"]) / 1_000_000, 4)


def _dump(obj) -> Optional[dict]:
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj
    for attr in ("model_dump", "dict"):
        fn = getattr(obj, attr, None)
        if callable(fn):
            try:
                return fn()
            except Exception:
                pass
    return None


async def _run_gpt(prompt: str, images: list[bytes], size: str) -> dict:
    """Same call Uri makes: the edit model when pictures are sent in, the generate model otherwise, medium."""
    from openai import AsyncOpenAI
    client = AsyncOpenAI(api_key=settings.openai_key_for("image"), timeout=300)
    model = settings.AI_IMAGE_MODEL_EDIT if images else settings.AI_IMAGE_MODEL_GENERATE
    start = time.monotonic()
    try:
        if images:
            files = [(f"reference-{i + 1}.png", data, "image/png") for i, data in enumerate(images)]
            resp = await client.images.edit(model=model, prompt=prompt, image=files, size=size, quality="medium", n=1)
        else:
            resp = await client.images.generate(model=model, prompt=prompt, size=size, quality="medium", n=1)
    finally:
        await client.close()
    b64 = resp.data[0].b64_json if resp.data else None
    if not b64:
        raise RuntimeError("OpenAI's answer had no image.")
    return {"image": base64.b64decode(b64), "cost": gpt_cost(_dump(getattr(resp, "usage", None))),
            "seconds": round(time.monotonic() - start, 1), "model": model}


async def _run_seedream(prompt: str, images: list[bytes], size: str) -> dict:
    out = await seedream.generate(prompt, images, size)
    cost = out.get("cost")
    return {"image": out["image"], "cost": round(cost * (1 + seedream.FEE), 4) if cost is not None else None,
            "seconds": out["seconds"], "model": seedream.MODEL}


async def _upload(data: bytes, folder: str) -> str:
    from app.utils.s3_upload import upload_bytes
    return await upload_bytes(data, folder=folder)


async def used_today(db) -> int:
    since = _now().replace(hour=0, minute=0, second=0, microsecond=0)
    return await db[COLLECTION].count_documents({"at": {"$gte": since}, "source": {"$ne": "app"}})


async def status(db) -> dict:
    return {
        "seedream_ready": bool(await seedream.resolve_key()),
        "gpt_models": {"new_picture": settings.AI_IMAGE_MODEL_GENERATE, "with_pictures": settings.AI_IMAGE_MODEL_EDIT},
        "seedream_model": seedream.MODEL,
        "used_today": await used_today(db),
        "daily_limit": settings.IMAGE_LAB_DAILY_LIMIT,
        "sizes": list(SIZES),
        "max_references": MAX_REFERENCES,
        "tally": await tally(db),
        "twin": twin_status(),
        "engine": await asyncio.get_running_loop().run_in_executor(None, image_engine.status),
    }


TWIN_MINUTES = (15, 30, 60, 120)
TWIN_MAX = 30


def twin_status() -> dict:
    sw = image_twin.read_switch()
    return {"on": sw["on"], "until": sw["until"], "max": sw["max"] or TWIN_MAX}


def set_twin(minutes: int, by: str) -> dict:
    """Turn twin mode on for this many minutes (0 turns it off)."""
    if minutes and minutes not in TWIN_MINUTES:
        raise LabError("Pick 15, 30, 60 or 120 minutes.")
    until = _now() + timedelta(minutes=minutes) if minutes else None
    image_twin.write_switch(bool(minutes), until, TWIN_MAX, by)
    return twin_status()


async def import_twin_runs(db) -> int:
    """Copy pictures twinned from the app (saved in S3 by app/core/image_twin.py) into the list."""
    known = {d["id"] async for d in db[COLLECTION].find({"source": "app"}, {"id": 1})}
    loop = asyncio.get_running_loop()
    new = await loop.run_in_executor(None, image_twin.pending_runs, known)
    for doc in new:
        try:
            doc["at"] = datetime.fromisoformat(str(doc["at"]).replace("Z", "+00:00"))
            await db[COLLECTION].update_one({"id": doc["id"]}, {"$setOnInsert": doc}, upsert=True)
        except Exception as e:
            print(f"[image-lab] twin run not imported: {type(e).__name__}: {str(e)[:160]}", flush=True)
    return len(new)


def check_request(prompt: str, size: str, engines: list[str], images: list[bytes]) -> None:
    if not prompt.strip():
        raise LabError("Write what the picture should show.")
    if len(prompt) > MAX_PROMPT:
        raise LabError(f"The instructions are too long (most {MAX_PROMPT} characters).")
    if size not in SIZES:
        raise LabError("Pick a square, portrait or landscape shape.")
    if not engines or any(e not in ENGINES for e in engines):
        raise LabError("Pick GPT, Seedream or both.")
    if len(images) > MAX_REFERENCES:
        raise LabError(f"Add at most {MAX_REFERENCES} pictures.")
    if any(len(i) > MAX_REFERENCE_BYTES for i in images):
        raise LabError("Each picture must be under 8 MB.")


async def run(db, *, prompt: str, size: str, engines: list[str], images: list[bytes], by: str) -> dict:
    """Run the request on each chosen model at the same time, save everything, return the saved run."""
    engines = [e for e in ENGINES if e in engines]  # fixed order, no repeats
    check_request(prompt, size, engines, images)
    if await used_today(db) >= settings.IMAGE_LAB_DAILY_LIMIT:
        raise LabError(f"Today's {settings.IMAGE_LAB_DAILY_LIMIT} test runs are used up. Try again tomorrow.")
    if "seedream" in engines and not await seedream.resolve_key():
        raise LabError("Seedream isn't set up on this server yet (no OpenRouter key).")

    runners = {"gpt": _run_gpt, "seedream": _run_seedream}
    image_twin.skip.set(True)   # this test already runs both models; don't twin its GPT call again
    outcomes = await asyncio.gather(*(runners[e](prompt, images, size) for e in engines), return_exceptions=True)

    run_id = uuid.uuid4().hex[:16]
    folder = f"image-lab/{run_id}"
    references = [await _upload(data, folder) for data in images]
    results = {}
    for engine, out in zip(engines, outcomes):
        if isinstance(out, Exception):
            msg = str(out) or type(out).__name__
            print(f"[image-lab] {engine} failed: {type(out).__name__}: {msg[:300]}", flush=True)
            results[engine] = {"error": msg[:300]}
            continue
        results[engine] = {"url": await _upload(out["image"], folder), "cost": out["cost"],
                           "seconds": out["seconds"], "model": out["model"]}
    doc = {"id": run_id, "at": _now(), "by": by, "prompt": prompt, "size": size, "engines": engines,
           "references": references, "results": results, "verdict": None}
    await db[COLLECTION].insert_one(dict(doc))
    return public(doc)


def public(doc: dict) -> dict:
    out = {k: v for k, v in doc.items() if k != "_id"}
    if isinstance(out.get("at"), datetime):
        out["at"] = out["at"].replace(tzinfo=out["at"].tzinfo or timezone.utc).isoformat()
    return out


async def recent(db, limit: int = 20) -> list[dict]:
    limit = max(1, min(int(limit or 20), 100))
    cur = db[COLLECTION].find({}, {"_id": 0}).sort("at", -1).limit(limit)
    return [public(d) async for d in cur]


async def set_verdict(db, run_id: str, verdict: Optional[str], by: str) -> Optional[dict]:
    if verdict is not None and verdict not in VERDICTS:
        raise LabError("Say GPT, Seedream or same.")
    doc = await db[COLLECTION].find_one({"id": run_id}, {"_id": 0})
    if not doc:
        return None
    if verdict in ("gpt", "seedream") and not (doc.get("results", {}).get(verdict) or {}).get("url"):
        raise LabError("That model has no picture in this test.")
    await db[COLLECTION].update_one({"id": run_id}, {"$set": {"verdict": verdict, "verdict_by": by,
                                                               "verdict_at": _now()}})
    doc.update(verdict=verdict, verdict_by=by)
    return public(doc)


async def tally(db) -> dict:
    """Which model looked better, over every judged test with both pictures; plus what they cost."""
    out = {"gpt": 0, "seedream": 0, "same": 0, "judged": 0, "gpt_cost": 0.0, "seedream_cost": 0.0, "both_runs": 0}
    since = _now() - timedelta(days=365)
    async for d in db[COLLECTION].find({"at": {"$gte": since}}, {"_id": 0, "results": 1, "verdict": 1}):
        r = d.get("results") or {}
        g, s = r.get("gpt") or {}, r.get("seedream") or {}
        if g.get("url") and s.get("url"):
            out["both_runs"] += 1
            out["gpt_cost"] += g.get("cost") or 0
            out["seedream_cost"] += s.get("cost") or 0
            if d.get("verdict") in VERDICTS:
                out[d["verdict"]] += 1
                out["judged"] += 1
    out["gpt_cost"] = round(out["gpt_cost"], 4)
    out["seedream_cost"] = round(out["seedream_cost"], 4)
    return out
