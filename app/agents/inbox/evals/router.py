"""Jane quality check: platform admins run the test conversations and read the scores.

A run takes a few minutes (each case is a real reply plus a grade), so it runs in the background
and is read back by id. Every run is kept, so two engines or two dates can be compared.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Body, Depends, HTTPException
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.auth_bearer import JWTBearer
from app.dependencies import get_db_dependency

router = APIRouter(prefix="/inbox/admin/evals", tags=["Unified Inbox — Jane quality check"])
COLLECTION = "inbox_evals"


async def _admin(token: dict, db) -> None:
    """Platform admins only: the same check as the Admin page."""
    from app.routers.admin_router import _is_admin_email
    email = (token.get("claims") or {}).get("email") or ""
    if not email or not await _is_admin_email(email, db):
        raise HTTPException(status_code=403, detail="Not authorized.")


async def _run_and_store(db, eval_id: ObjectId, engine: str, model: str, case_ids: Optional[list[str]]) -> None:
    from . import runner

    async def progress(done: int, total: int) -> None:
        if done % 5 == 0 or done == total:
            await db[COLLECTION].update_one({"_id": eval_id}, {"$set": {"progress": {"done": done, "total": total}}})
    try:
        out = await runner.run(engine, model, case_ids, progress)
        await db[COLLECTION].update_one({"_id": eval_id}, {"$set": {
            "status": "done", "finished_at": datetime.now(timezone.utc), **out}})
    except Exception as e:
        await db[COLLECTION].update_one({"_id": eval_id}, {"$set": {
            "status": "failed", "error": f"{type(e).__name__}: {str(e)[:300]}", "finished_at": datetime.now(timezone.utc)}})


@router.post("")
async def start_eval(engine: str = Body("current", embed=True), model: str = Body("gpt-4o-mini", embed=True),
                     case_ids: Optional[list[str]] = Body(None, embed=True), note: str = Body("", embed=True),
                     db: AsyncIOMotorDatabase = Depends(get_db_dependency), token: dict = Depends(JWTBearer())) -> dict:
    await _admin(token, db)
    from . import runner
    from ..agent import schedule
    if engine not in runner.ENGINES:
        raise HTTPException(status_code=400, detail=f"engine must be one of {sorted(runner.ENGINES)}")
    res = await db[COLLECTION].insert_one({
        "status": "running", "engine": engine, "model": model, "case_ids": case_ids, "note": note[:200],
        "started_at": datetime.now(timezone.utc), "started_by": (token.get("claims") or {}).get("email", ""),
        "progress": {"done": 0, "total": len(case_ids) if case_ids else len(runner.CASES)}})
    schedule(_run_and_store(db, res.inserted_id, engine, model, case_ids))
    return {"eval_id": str(res.inserted_id)}


@router.get("")
async def list_evals(db: AsyncIOMotorDatabase = Depends(get_db_dependency), token: dict = Depends(JWTBearer())) -> dict:
    await _admin(token, db)
    rows = await db[COLLECTION].find({}, {"results": 0}).sort("started_at", -1).to_list(30)
    return {"evals": [{**{k: v for k, v in r.items() if k != "_id"}, "id": str(r["_id"])} for r in rows]}


@router.get("/{eval_id}")
async def get_eval(eval_id: str, full: bool = False, db: AsyncIOMotorDatabase = Depends(get_db_dependency),
                   token: dict = Depends(JWTBearer())) -> dict:
    await _admin(token, db)
    if not ObjectId.is_valid(eval_id):
        raise HTTPException(status_code=404, detail="Not found")
    row = await db[COLLECTION].find_one({"_id": ObjectId(eval_id)}, None if full else {"results": 0})
    if not row:
        raise HTTPException(status_code=404, detail="Not found")
    return {**{k: v for k, v in row.items() if k != "_id"}, "id": eval_id}
