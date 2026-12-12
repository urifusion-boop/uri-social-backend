"""
A submitted bug report is emailed to the team — app/routers/bug_report_router.py.
It used to be saved and sent to Sentry only, so nobody was told.
"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.auth_bearer import JWTBearer
from app.core.config import settings
from app.dependencies import get_db_dependency
from app.routers import bug_report_router as mod
from app.services.EmailService import email_service


class FakeCollection:
    def __init__(self):
        self.docs = []

    async def insert_one(self, doc):
        self.docs.append(dict(doc))


class FakeDB:
    def __init__(self):
        self.cols = {}

    def __getitem__(self, name):
        return self.cols.setdefault(name, FakeCollection())


REPORT = {
    "category": "content",
    "title": "Images not loading",
    "description": "The workspace shows a blank box.",
    "steps_to_reproduce": "1. Open Content Library",
    "page_url": "https://www.urisocial.com/workspace/?tab=library",
    "browser_info": "Chrome 142 on Windows",
}


@pytest.fixture
def env(monkeypatch):
    db = FakeDB()
    sent = []
    claims = {"userId": "u1", "email": "owner@example.com"}

    async def fake_send(**kwargs):
        sent.append(kwargs)
        return True

    monkeypatch.setattr(email_service, "send_raw_email", fake_send)

    app = FastAPI()
    app.include_router(mod.router)
    app.dependency_overrides[get_db_dependency] = lambda: db
    for route in mod.router.routes:
        for dep in route.dependant.dependencies:
            if isinstance(dep.call, JWTBearer):
                app.dependency_overrides[dep.call] = lambda: {"claims": claims}
    return TestClient(app), db, sent, claims


def _submit(client, **changes):
    return client.post("/bug-reports/report", json={**REPORT, **changes})


def test_a_report_is_emailed_to_the_team(env):
    client, db, sent, _ = env
    r = _submit(client)
    assert r.json()["status"] is True

    (mail,) = sent
    assert mail["to_email"] == "urifusion@gmail.com"
    assert mail["reply_to"] == "owner@example.com"
    assert "Images not loading" in mail["subject"] and "content" in mail["subject"]
    report_id = db["bug_reports"].docs[0]["report_id"]
    for expected in ("The workspace shows a blank box.", "1. Open Content Library", "owner@example.com",
                     "tab=library", "Chrome 142 on Windows", report_id):
        assert expected in mail["html_body"], expected


def test_what_the_reporter_typed_is_escaped(env):
    client, _, sent, _ = env
    _submit(client, description="<script>alert(1)</script>")
    assert "<script>" not in sent[0]["html_body"]
    assert "&lt;script&gt;" in sent[0]["html_body"]


def test_a_title_cannot_add_email_headers(env):
    client, _, sent, _ = env
    _submit(client, title="Broken\r\nBcc: someone@example.com")
    assert "\r" not in sent[0]["subject"] and "\n" not in sent[0]["subject"]


def test_every_listed_address_is_told(env, monkeypatch):
    client, _, sent, _ = env
    monkeypatch.setattr(settings, "BUG_REPORT_EMAILS", "a@example.com, b@example.com")
    _submit(client)
    assert [m["to_email"] for m in sent] == ["a@example.com", "b@example.com"]


def test_no_addresses_means_no_email_and_the_report_is_still_saved(env, monkeypatch):
    client, db, sent, _ = env
    monkeypatch.setattr(settings, "BUG_REPORT_EMAILS", "")
    assert _submit(client).json()["status"] is True
    assert sent == [] and len(db["bug_reports"].docs) == 1


def test_a_broken_mail_server_does_not_fail_the_report(env, monkeypatch):
    client, db, _, _ = env

    async def broken(**kwargs):
        raise RuntimeError("smtp down")

    monkeypatch.setattr(email_service, "send_raw_email", broken)
    r = _submit(client)
    assert r.status_code == 200 and r.json()["status"] is True
    assert len(db["bug_reports"].docs) == 1


def test_a_reporter_with_no_email_on_their_login_still_gets_through(env):
    client, _, sent, claims = env
    claims.pop("email")
    _submit(client)
    assert sent[0]["reply_to"] is None
