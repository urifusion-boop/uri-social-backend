"""Admin endpoints for the AI model retirement check."""
from fastapi import APIRouter, Depends
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.database import get_db
from app.model_watch import check
from app.routers.admin_router import verify_admin

router = APIRouter(prefix="/api/admin/model-retirements", tags=["Admin"])


@router.get("")
async def latest_report(admin_user: dict = Depends(verify_admin), db: AsyncIOMotorDatabase = Depends(get_db)):
    """The most recent check (runs monthly on the 1st, or on demand below)."""
    return {"report": await check.latest(db)}


@router.post("/run")
async def run_now(email: bool = False, admin_user: dict = Depends(verify_admin),
                  db: AsyncIOMotorDatabase = Depends(get_db)):
    """Run the check now. Updates the dashboard alert; emails the admins only if email=true."""
    return {"report": await check.run(db, send_email=email)}
