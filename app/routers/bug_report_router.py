from fastapi import APIRouter, BackgroundTasks, Depends, Query
from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.auth_bearer import JWTBearer
from app.core.config import settings
from app.dependencies import get_db_dependency
from app.routers.public_forms_router import _email_html
from app.services.EmailService import email_service

router = APIRouter(prefix="/bug-reports", tags=["Bug Reports"])


class BugReportRequest(BaseModel):
    category: str = Field(..., description="Category: ui | content | posting | billing | performance | other")
    title: str = Field(..., min_length=5, max_length=200)
    description: str = Field(..., min_length=10, max_length=5000)
    steps_to_reproduce: Optional[str] = Field(None, max_length=2000)
    page_url: Optional[str] = Field(None, max_length=500)
    browser_info: Optional[str] = Field(None, max_length=500)


def _get_user_id(token: dict) -> str:
    return token.get("claims", {}).get("userId", "")


async def _email_team(report: dict, reporter_email: Optional[str]) -> None:
    """Tell the team about a new report. Runs after the response, so a slow or broken mail server never
    holds up or fails the person reporting; the report is already saved."""
    title = f"[Bug Report] {report['category']}: {report['title']}"
    subject = " ".join(title.split())[:150]  # one line: a header must not carry a line break
    body = _email_html(
        "New bug report",
        {
            "Title": report["title"],
            "Category": report["category"],
            "From": reporter_email or f"user {report['user_id']}",
            "Steps": report["steps_to_reproduce"] or "-",
            "Page": report["page_url"] or "-",
            "Browser": report["browser_info"] or "-",
            "Report ID": report["report_id"],
        },
        report["description"],
    )
    for to in [a.strip() for a in (settings.BUG_REPORT_EMAILS or "").split(",") if a.strip()]:
        try:
            ok = await email_service.send_raw_email(
                to_email=to, subject=subject, html_body=body, reply_to=reporter_email
            )
        except Exception as e:
            ok = False
            print(f"⚠️ Bug report email failed: {e}")
        print(f"{'📧 Bug report emailed' if ok else '⚠️ Bug report NOT emailed'} | report_id={report['report_id']} -> {to}")


@router.post("/report")
async def report_bug(
    body: BugReportRequest,
    background: BackgroundTasks,
    token: dict = Depends(JWTBearer()),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    user_id = _get_user_id(token)
    if not user_id:
        return {"status": False, "responseCode": 401, "responseMessage": "Unauthorized"}

    report_id = f"bug_{user_id}_{int(datetime.utcnow().timestamp() * 1000)}"
    doc = {
        "report_id": report_id,
        "user_id": user_id,
        "category": body.category,
        "title": body.title,
        "description": body.description,
        "steps_to_reproduce": body.steps_to_reproduce,
        "page_url": body.page_url,
        "browser_info": body.browser_info,
        "status": "open",
        "created_at": datetime.utcnow(),
    }

    await db["bug_reports"].insert_one(doc)
    print(f"🐛 Bug report submitted | report_id={report_id} user_id={user_id} category={body.category} title={body.title!r}")

    try:
        import sentry_sdk
        with sentry_sdk.push_scope() as scope:
            scope.set_tag("report_id", report_id)
            scope.set_tag("category", body.category)
            scope.set_user({"id": user_id})
            scope.set_extra("title", body.title)
            scope.set_extra("description", body.description)
            scope.set_extra("steps_to_reproduce", body.steps_to_reproduce)
            scope.set_extra("page_url", body.page_url)
            scope.set_extra("browser_info", body.browser_info)
            sentry_sdk.capture_message(
                f"[Bug Report] {body.category.upper()}: {body.title}",
                level="warning",
            )
    except Exception as sentry_err:
        print(f"⚠️ Sentry capture failed (non-blocking): {sentry_err}")

    background.add_task(_email_team, doc, token.get("claims", {}).get("email"))

    return {
        "status": True,
        "responseCode": 200,
        "responseMessage": "Bug report submitted. Thank you for helping us improve!",
        "responseData": {"report_id": report_id},
    }


@router.get("/")
async def list_bug_reports(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    category: Optional[str] = None,
    status: Optional[str] = None,
    token: dict = Depends(JWTBearer()),
    db: AsyncIOMotorDatabase = Depends(get_db_dependency),
):
    """List bug reports — returns own reports for regular users."""
    user_id = _get_user_id(token)
    if not user_id:
        return {"status": False, "responseCode": 401, "responseMessage": "Unauthorized"}

    query: dict = {"user_id": user_id}
    if category:
        query["category"] = category
    if status:
        query["status"] = status

    skip = (page - 1) * page_size
    total = await db["bug_reports"].count_documents(query)
    cursor = db["bug_reports"].find(query).sort("created_at", -1).skip(skip).limit(page_size)
    reports = []
    async for doc in cursor:
        doc.pop("_id", None)
        reports.append(doc)

    return {
        "status": True,
        "responseCode": 200,
        "responseMessage": "Bug reports retrieved.",
        "responseData": {"reports": reports, "total": total, "page": page, "page_size": page_size},
    }
