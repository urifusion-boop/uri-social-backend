"""The monthly AI model retirement check (app/model_watch)."""
import asyncio
from datetime import date

import pytest

from app.model_watch import check, inventory, sources

OPENAI_PAGE = """
| Shutdown date    | Affected model                          | Status     | Recommended replacement | Notice date  |
| ---------------- | --------------------------------------- | ---------- | ----------------------- | ------------ |
| **Dec 11, 2026** | `gpt-5`, `gpt-5-2025-08-07`             | Deprecated | `gpt-6.2-sol`           | Jun 11, 2026 |
| **Jan 14, 2027** | GPT-4o (`gpt-4o-2024-08-06`, `gpt-4o-2024-11-20`) | Deprecated | `gpt-6-luna` | Oct 14, 2026 |
| **Feb 10, 2027** | `gpt-image-2`, `gpt-image-2-2026-04-21` | Deprecated | `gpt-image-2.6-sunburst` or `gpt-image-2.6-flare` | Nov 10, 2026 |
| **Feb 26, 2027** | `whisper-1`                             | Deprecated | `gpt-live-transcribe` or `gpt-transcribe` | Aug 26, 2026 |

| Shutdown date | Model or endpoint | Recommended replacement | Notice date |
| ------------- | ----------------- | ----------------------- | ----------- |
| **Oct 23, 2026** | `gpt-4o-2024-05-13` | `gpt-5.6-sol` | Apr 22, 2026 |
| **Oct 23, 2026** | `gpt-image-1` | `gpt-image-2.5-sunburst` | Apr 22, 2026 |
| **May 12, 2026** | `dall-e-2` | [Image generation guide](https://example.com) | Nov 12, 2025 |
| **Dec 3, 2022** | `/v1/answers` | [View transition guide](https://example.com) | Jun 3, 2022 |
"""

GOOGLE_PAGE = """
## Imagen models
{% table %}
  * Model
  * Release date
  * Shutdown date
  * Recommended replacement

  ---

  * `imagen-4.0-ultra-generate-001`
  * June 24, 2025
  * August 17, 2026
  * `gemini-nano-banana-2.1`

  ---

  * `gemini-3.5-flash-lite`
  * July 21, 2026
  * No shutdown date announced
  *
{% /table %}
"""


def test_openai_page_is_parsed():
    t = sources.parse_openai(OPENAI_PAGE)
    assert t["gpt-5"].shutdown == date(2026, 12, 11) and t["gpt-5"].replacement == "gpt-6.2-sol"
    assert t["gpt-image-2"].shutdown == date(2027, 2, 10)
    assert t["gpt-image-2"].replacement == "gpt-image-2.6-sunburst or gpt-image-2.6-flare"
    assert t["dall-e-2"].replacement == "Image generation guide"  # markdown link -> its text
    assert t["gpt-image-1"].shutdown == date(2026, 10, 23)  # the older 4-column table
    assert "/v1/answers" not in t  # endpoints are not models


def test_bare_name_takes_its_newest_snapshot():
    """gpt-4o-2024-05-13 went in Oct 2026, but gpt-4o itself (-> 2024-08-06) runs until Jan 2027."""
    t = sources.parse_openai(OPENAI_PAGE)
    hit = sources.find(t, "gpt-4o")
    assert hit.shutdown == date(2027, 1, 14) and hit.replacement == "gpt-6-luna"
    assert sources.find(t, "gpt-6-luna") is None


def test_google_page_is_parsed_and_current_models_are_skipped():
    t = sources.parse_google(GOOGLE_PAGE)
    assert t["imagen-4.0-ultra-generate-001"].shutdown == date(2026, 8, 17)
    assert t["imagen-4.0-ultra-generate-001"].replacement == "gemini-nano-banana-2.1"
    assert "gemini-3.5-flash-lite" not in t  # listed, but no shutdown date: not deprecated


def test_judge_statuses():
    today = date(2026, 12, 4)
    dep = lambda d: sources.Retirement("m", "openai", d, "new")  # noqa: E731
    assert check.judge("m", dep(date(2026, 10, 23)), True, today)["status"] == "shut_down"
    soon = check.judge("m", dep(date(2026, 12, 11)), True, today)
    assert soon["status"] == "retiring_soon" and soon["days_left"] == 7
    assert check.judge("m", dep(date(2027, 12, 1)), True, today)["status"] == "deprecated"
    assert check.judge("m", None, False, today)["status"] == "not_found"
    assert check.judge("m", None, None, today)["status"] == "ok"  # list unreadable: don't guess
    assert check.judge("m", None, True, today)["status"] == "ok"


def test_inventory_reads_literals_and_skips_labels(tmp_path):
    (tmp_path / "svc.py").write_text(
        'A = "gpt-4o-mini"\nB = f"openai/gpt-5.5"\nC = "gpt-image-2-edit"\nD = "not a model"\n'
        '# "gpt-4o" in a comment is ignored\n'
    )
    found = inventory.scan_source(tmp_path)
    assert found == {"gpt-4o-mini": ["app/svc.py:1"], "gpt-5.5": ["app/svc.py:2"]}


def test_inventory_skips_lookup_tables():
    found = inventory.scan_source()
    for where in [w for ws in found.values() for w in ws]:
        assert "core/ai_models.py" not in where and "model_watch/" not in where


def test_names_the_adapter_reroutes_are_reported_as_what_they_reach(monkeypatch):
    monkeypatch.setattr(inventory, "scan_source", lambda: {"gpt-image-2": ["app/x.py:3"], "gpt-5.5": ["app/y.py:1"]})
    monkeypatch.setattr(inventory, "scan_settings", lambda: {})
    monkeypatch.setattr(inventory, "_runtime_targets",
                        lambda m: ["gpt-image-2.6-flare", "gpt-image-2.6-sunburst"] if m == "gpt-image-2" else [m])
    usage = inventory.collect()
    assert "gpt-image-2" not in usage or "uri-social-backend" not in usage["gpt-image-2"]
    assert usage["gpt-image-2.6-flare"]["uri-social-backend"] == ["app/x.py:3 (written as gpt-image-2)"]
    assert usage["gpt-5.5"]["uri-social-backend"] == ["app/y.py:1"]


def test_other_services_are_in_the_inventory():
    usage = inventory.collect()
    assert "jane-whatsapp-reply" in usage["gpt-4o-mini"]
    assert "shiplog-backend" in usage["whisper-1"]


mongomock_motor = pytest.importorskip("mongomock_motor")


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _fake_sources(monkeypatch, oai_page=OPENAI_PAGE, fail_google=False):
    async def oai():
        return sources.parse_openai(oai_page)

    async def goog():
        if fail_google:
            raise RuntimeError("down")
        return sources.parse_google(GOOGLE_PAGE)

    async def models(_key):
        return {"gpt-5", "gpt-4o-mini", "gpt-image-2", "gemini-3.5-flash-lite"}

    monkeypatch.setattr(sources, "fetch_openai_deprecations", oai)
    monkeypatch.setattr(sources, "fetch_google_deprecations", goog)
    monkeypatch.setattr(sources, "openai_models", models)
    monkeypatch.setattr(sources, "gemini_models", models)


def test_run_stores_report_raises_alert_and_emails(monkeypatch):
    from app.core.config import settings
    from app.services import platform_alerts

    db = mongomock_motor.AsyncMongoMockClient()["model_watch_test"]
    _fake_sources(monkeypatch)
    monkeypatch.setattr(inventory, "collect", lambda: {
        "gpt-5": {"uri-social-backend": ["app/a.py:1"]},
        "gpt-image-2": {"whatsapp-agent": ["image service"]},
        "gemini-3.5-flash-lite": {"uri-social-backend": ["app/b.py:2"]},
    })
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "k")
    monkeypatch.setattr(settings, "GOOGLE_GEMINI_API_KEY", "k")
    alert_emails, reports = [], []

    async def alert_email(*a, **kw):
        alert_emails.append(a)
        return 1, []
    monkeypatch.setattr(platform_alerts, "_email_admins", alert_email)

    async def report_email(r):
        reports.append(r)
    monkeypatch.setattr(check, "email_report", report_email)

    report = _run(check.run(db, send_email=True))
    by_model = {i["model"]: i for i in report["items"]}
    assert by_model["gpt-5"]["status"] in ("retiring_soon", "shut_down")
    assert by_model["gemini-3.5-flash-lite"]["status"] == "ok"
    assert report["items"][-1]["model"] == "gemini-3.5-flash-lite"  # worst first
    assert _run(check.latest(db))["needs_action"] == report["needs_action"] >= 1
    alert = _run(db["platform_alerts"].find_one({"kind": check.ALERT_KIND}))
    assert alert and alert["dismissed_at"] is None
    assert alert_emails == []  # dashboard alert only; the report email carries the detail
    assert len(reports) == 1


def test_all_clear_clears_the_alert_and_a_dead_source_is_reported(monkeypatch):
    from app.core.config import settings
    from app.services import platform_alerts

    db = mongomock_motor.AsyncMongoMockClient()["model_watch_test2"]
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "k")
    monkeypatch.setattr(settings, "GOOGLE_GEMINI_API_KEY", "k")
    monkeypatch.setattr(inventory, "collect", lambda: {"gpt-4o-mini": {"uri-social-backend": ["app/a.py:1"]}})

    async def noop(*a, **kw):
        return 1, []
    monkeypatch.setattr(platform_alerts, "_email_admins", noop)
    _run(platform_alerts.raise_alert(db, check.ALERT_KIND, "old", "old"))

    _fake_sources(monkeypatch, fail_google=True)
    report = _run(check.run(db, send_email=False))
    assert report["needs_action"] == 0 and report["source_errors"] == ["Google deprecations page: RuntimeError: down"]
    assert _run(db["platform_alerts"].find_one({"kind": check.ALERT_KIND}))["dismissed_at"] is None  # still flagged

    _fake_sources(monkeypatch)
    _run(check.run(db, send_email=False))
    assert _run(db["platform_alerts"].find_one({"kind": check.ALERT_KIND}))["dismissed_at"] is not None


def test_report_email_renders():
    from app.services.EmailService import _get_jinja_env

    html = _get_jinja_env().get_template("model_retirement_report.html").render(
        checked_on="01 Jan 2027", warn_days=90, ok_count=3, total=5, source_errors=["x: down"],
        app_url="https://www.urisocial.com",
        attention=[{"model": "gpt-image-2", "status": "retiring_soon", "shutdown": "2027-02-10", "days_left": 40,
                    "replacement": "gpt-image-2.6-flare", "used_in": {"uri-social-backend": [], "whatsapp-agent": []}}],
        later=[{"model": "whisper-1", "shutdown": "2027-02-26"}],
    )
    assert "gpt-image-2" in html and "40 days" in html and "uri-social-backend, whatsapp-agent" in html
    assert "x: down" in html and "whisper-1 (2027-02-26)" in html
