"""Build the report, keep it, and tell the admins."""
from __future__ import annotations

import asyncio
from datetime import date, datetime
from typing import Optional

from app.model_watch import inventory, sources

COLLECTION = "model_retirement_reports"
ALERT_KIND = "ai_model_retirements"
WARN_DAYS = 90  # a shutdown this close needs work scheduled now

# Worst first; also the order the report lists models in.
STATUS_ORDER = ("shut_down", "retiring_soon", "not_found", "deprecated", "ok")
NEEDS_ACTION = ("shut_down", "retiring_soon", "not_found")

GOOGLE_PREFIXES = ("gemini-", "imagen-", "veo-")


def provider_of(model: str) -> str:
    return "google" if model.startswith(GOOGLE_PREFIXES) else "openai"


def judge(model: str, dep: Optional[sources.Retirement], available: Optional[bool], today: date) -> dict:
    """One model's verdict. `available` is None when the provider's model list couldn't be read."""
    days_left = (dep.shutdown - today).days if dep and dep.shutdown else None
    if dep and dep.shutdown and days_left <= 0:
        status = "shut_down"
    elif dep and dep.shutdown and days_left <= WARN_DAYS:
        status = "retiring_soon"
    elif available is False:
        # Not on the provider's list and no deprecation notice: gone without notice, a typo,
        # or a label in our code that isn't a real model id. Worth a look either way.
        status = "not_found"
    elif dep:
        status = "deprecated"
    else:
        status = "ok"
    return {
        "model": model,
        "provider": provider_of(model),
        "status": status,
        "shutdown": dep.shutdown.isoformat() if dep and dep.shutdown else None,
        "days_left": days_left,
        "replacement": dep.replacement if dep else "",
        "available": available,
    }


async def _safe(label: str, coro, errors: list[str]):
    try:
        return await coro
    except Exception as e:  # one source down mustn't stop the rest of the report
        errors.append(f"{label}: {type(e).__name__}: {str(e)[:200]}")
        return None


async def build_report(today: Optional[date] = None) -> dict:
    from app.core.config import settings

    today = today or datetime.utcnow().date()
    errors: list[str] = []
    usage = await asyncio.to_thread(inventory.collect)  # reads every source file; keep it off the event loop

    oai_key = settings.OPENAI_API_KEY
    gem_key = settings.GOOGLE_GEMINI_API_KEY
    oai_dep, g_dep, oai_list, g_list = await asyncio.gather(
        _safe("OpenAI deprecations page", sources.fetch_openai_deprecations(), errors),
        _safe("Google deprecations page", sources.fetch_google_deprecations(), errors),
        _safe("OpenAI model list", sources.openai_models(oai_key), errors) if oai_key else asyncio.sleep(0),
        _safe("Gemini model list", sources.gemini_models(gem_key), errors) if gem_key else asyncio.sleep(0),
    )

    items = []
    for model, used_in in usage.items():
        prov = provider_of(model)
        table = (oai_dep if prov == "openai" else g_dep) or {}
        listed = oai_list if prov == "openai" else g_list
        item = judge(model, sources.find(table, model), (model in listed) if listed else None, today)
        item["used_in"] = used_in
        items.append(item)
    items.sort(key=lambda i: (STATUS_ORDER.index(i["status"]), i["days_left"] if i["days_left"] is not None else 10**6, i["model"]))

    counts = {s: sum(1 for i in items if i["status"] == s) for s in STATUS_ORDER}
    return {
        "run_at": datetime.utcnow(),
        "checked_on": today.isoformat(),
        "warn_days": WARN_DAYS,
        "counts": counts,
        "needs_action": sum(counts[s] for s in NEEDS_ACTION),
        "items": items,
        "source_errors": errors,
        "sources": [sources.OPENAI_DEPRECATIONS, sources.GOOGLE_DEPRECATIONS],
    }


def summary(report: dict) -> str:
    """One paragraph for the dashboard alert."""
    bits = []
    for i in report["items"]:
        if i["status"] == "shut_down":
            bits.append(f"{i['model']} is already switched off ({i['shutdown']})")
        elif i["status"] == "retiring_soon":
            bits.append(f"{i['model']} shuts down {i['shutdown']} ({i['days_left']} days)")
        elif i["status"] == "not_found":
            bits.append(f"{i['model']} isn't on the provider's model list")
    text = "; ".join(bits[:8]) + ("; and more" if len(bits) > 8 else "")
    if report["source_errors"]:
        text += (". " if text else "") + "Some sources could not be read: " + " | ".join(report["source_errors"])
    return text + ". Open Admin → AI models for where each one is used and its replacement."


async def run(db, send_email: bool = True) -> dict:
    """Build and store a report; raise (or clear) the dashboard alert; email it if asked."""
    from app.services import platform_alerts

    report = await build_report()
    await db[COLLECTION].insert_one(dict(report))

    if report["needs_action"] or report["source_errors"]:
        await platform_alerts.raise_alert(
            db, ALERT_KIND,
            f"AI models: {report['needs_action']} need attention",
            summary(report),
            email=False,  # the monthly report email below carries the detail
        )
    else:
        existing = await db["platform_alerts"].find_one({"kind": ALERT_KIND, "dismissed_at": None})
        if existing:
            await platform_alerts.dismiss_alert(db, ALERT_KIND)

    if send_email:
        await email_report(report)
    report.pop("_id", None)
    return report


async def email_report(report: dict) -> None:
    from app.core.config import settings
    from app.services.EmailService import email_service

    admins = [e.strip() for e in (settings.PLATFORM_ALERT_EMAILS or "").split(",") if e.strip()]
    attention = [i for i in report["items"] if i["status"] in NEEDS_ACTION]
    later = [i for i in report["items"] if i["status"] == "deprecated"]
    vars_ = {
        "checked_on": datetime.fromisoformat(report["checked_on"]).strftime("%d %b %Y"),
        "attention": attention,
        "later": later,
        "ok_count": report["counts"]["ok"],
        "total": len(report["items"]),
        "warn_days": report["warn_days"],
        "source_errors": report["source_errors"],
        "app_url": (settings.WEB_APP_URL or "").strip("'\"") or "https://www.urisocial.com",
    }
    subject = (f"[URI Social] AI models: {len(attention)} need attention" if attention
               else "[URI Social] AI models: monthly check, all clear")
    for addr in admins:
        try:
            await email_service.send_email(addr, subject, "model_retirement_report", vars_)
        except Exception as e:
            print(f"[model_watch] failed to email {addr}: {e}")


async def latest(db) -> Optional[dict]:
    doc = await db[COLLECTION].find_one({}, sort=[("run_at", -1)])
    if doc:
        doc.pop("_id", None)
    return doc
