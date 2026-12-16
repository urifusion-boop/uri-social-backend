"""Admin endpoints for the Image test page (see app/image_lab/__init__.py)."""
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel

from app.core import image_engine, seedream
from app.database import get_db
from app.image_lab import service
from app.routers.admin_router import verify_admin

router = APIRouter(prefix="/api/admin/image-lab", tags=["Admin"])


def _who(admin_user: dict) -> str:
    return ((admin_user or {}).get("claims") or {}).get("email") or "admin"


@router.get("")
async def overview(admin_user: dict = Depends(verify_admin), db: AsyncIOMotorDatabase = Depends(get_db)):
    """Is Seedream set up, today's runs against the limit, the tally, and the recent tests."""
    try:
        await service.import_twin_runs(db)
    except Exception as e:      # the page still works without the app's twinned pictures
        print(f"[image-lab] twin import failed: {type(e).__name__}: {str(e)[:160]}", flush=True)
    return {"status": await service.status(db), "runs": await service.recent(db, 20)}


@router.post("/run")
async def run_test(
    prompt: str = Form(...),
    size: str = Form("1024x1536"),
    engines: str = Form("gpt,seedream"),
    images: Optional[List[UploadFile]] = File(None),
    admin_user: dict = Depends(verify_admin),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Send the same request to the chosen models at once. Takes 10-60 seconds."""
    files = [f for f in (images or []) if f is not None and f.filename]
    if len(files) > service.MAX_REFERENCES:
        raise HTTPException(status_code=400, detail=f"Add at most {service.MAX_REFERENCES} pictures.")
    data = []
    for f in files:
        if (f.content_type or "") not in ("image/png", "image/jpeg", "image/webp"):
            raise HTTPException(status_code=400, detail="Pictures must be PNG, JPG or WEBP.")
        data.append(await f.read())
    try:
        run = await service.run(db, prompt=prompt, size=size,
                                engines=[e.strip().lower() for e in engines.split(",") if e.strip()],
                                images=data, by=_who(admin_user))
    except service.LabError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"run": run, "status": await service.status(db)}


class VerdictBody(BaseModel):
    verdict: Optional[str] = None  # gpt | seedream | same | None to clear


@router.post("/runs/{run_id}/verdict")
async def judge(run_id: str, body: VerdictBody, admin_user: dict = Depends(verify_admin),
                db: AsyncIOMotorDatabase = Depends(get_db)):
    """Record which picture looked better (counts towards the tally)."""
    try:
        run = await service.set_verdict(db, run_id, body.verdict, _who(admin_user))
    except service.LabError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if run is None:
        raise HTTPException(status_code=404, detail="Test not found.")
    return {"run": run, "tally": await service.tally(db)}


class TwinBody(BaseModel):
    minutes: int = 30  # 15, 30, 60 or 120; 0 turns it off


@router.post("/twin")
async def twin(body: TwinBody, admin_user: dict = Depends(verify_admin)):
    """Turn twin mode on or off: pictures made anywhere in the app on this server are also made by Seedream."""
    if body.minutes and not await seedream.resolve_key():
        raise HTTPException(status_code=400, detail="Seedream isn't set up on this server yet (no OpenRouter key).")
    try:
        return {"twin": service.set_twin(body.minutes, _who(admin_user))}
    except service.LabError as e:
        raise HTTPException(status_code=400, detail=str(e))


class EngineBody(BaseModel):
    main: str  # "seedream" or "gpt"


@router.get("/engine")
async def engine(admin_user: dict = Depends(verify_admin)):
    """Which model makes the app's pictures, and what happened to today's pictures."""
    import asyncio
    loop = asyncio.get_running_loop()
    summary = await loop.run_in_executor(None, image_engine.summary)
    return {"engine": image_engine.status(), "seedream_ready": bool(await seedream.resolve_key()), "today": summary}


@router.post("/engine")
async def set_engine(body: EngineBody, admin_user: dict = Depends(verify_admin)):
    """Make Seedream the main image model (GPT steps in when it fails), or go back to GPT only."""
    if body.main not in ("seedream", "gpt"):
        raise HTTPException(status_code=400, detail="Choose seedream or gpt.")
    if body.main == "seedream" and not await seedream.resolve_key():
        raise HTTPException(status_code=400, detail="Seedream isn't set up on this server yet (no OpenRouter key).")
    image_engine.write_switch(body.main, _who(admin_user))
    return {"engine": image_engine.status()}
