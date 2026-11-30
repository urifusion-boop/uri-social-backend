"""
Errors reach people as sentences: technical text (provider replies with codes, Python's
own errors, JSON, URLs with tokens) is swapped for a plain one at every exit — the
HTTPException handler, unhandled crashes, and UriResponse.error_response. Messages we
wrote for people pass through unchanged.
"""
import pytest
from fastapi import APIRouter, HTTPException
from fastapi.testclient import TestClient

from app.core.plain_errors import SERVER, is_technical, plain, plain_detail
from app.domain.responses.uri_response import UriResponse

TECHNICAL = [
    ("ad creation: Replies optimisation can only be used (code=100, subcode=1815707)", "Facebook"),
    ("'NoneType' object has no attribute 'get'", "Something went wrong"),
    ("'brand_id'", "Something went wrong"),
    ("Error code: 429 - {'error': {'message': 'quota', 'type': 'insufficient_quota'}}", "Our AI is busy"),
    ("Client error '400 Bad Request' for url 'https://graph.facebook.com/v20.0/me?access_token=EAA'", "Facebook"),
    ("ReadTimeout('')", "took too long"),
    ("E11000 duplicate key error collection: users index: email_1", "already exists"),
    ("Error validating access token: Session has expired", "Reconnect it in Connected Accounts"),
    ("Traceback (most recent call last):\n  File \"x.py\", line 3", "Something went wrong"),
    ("{'error': {'error_user_msg': 'Your ad set budget must be more than NGN1,400.00'}}",
     "Facebook said: Your ad set budget must be more than NGN1,400.00."),
]

READABLE = [
    "Each ad set needs at least ₦1,500 a day. Raise the budget or test fewer ads.",
    "Your Facebook Page doesn't have WhatsApp linked yet, so Meta won't run an ad that opens a WhatsApp chat.",
    "Enter the code WhatsApp sends to that phone.",
    "Choose a Page (or two) to connect.",
    "Plan not found",
]


@pytest.mark.parametrize("raw,expected", TECHNICAL)
def test_technical_text_becomes_a_sentence(raw, expected):
    assert is_technical(raw)
    shown = plain(raw, 502)
    assert expected in shown
    for leak in ("code=", "subcode", "Traceback", "NoneType", "access_token", "{'"):
        assert leak not in shown


@pytest.mark.parametrize("text", READABLE)
def test_readable_messages_are_left_alone(text):
    assert not is_technical(text)
    assert plain(text, 400) == text


def test_structured_details_keep_their_shape():
    detail = {"code": "not_linked", "message": "KeyError: 'page_id'", "page_id": "123"}
    out = plain_detail(detail, 400)
    assert out["code"] == "not_linked" and out["page_id"] == "123"
    assert "KeyError" not in out["message"]


def test_uri_response_error_message_is_plain():
    body = UriResponse.error_response("'NoneType' object is not subscriptable", 500)
    assert body["responseMessage"] == SERVER
    assert UriResponse.error_response("Plan not found", 404)["responseMessage"] == "Plan not found"


def _client():
    from app.main import app
    router = APIRouter()

    @router.get("/__plain_errors/raw")
    async def raw():
        raise HTTPException(status_code=502, detail="ad creation: x (code=100, subcode=1815707)")

    @router.get("/__plain_errors/readable")
    async def readable():
        raise HTTPException(status_code=400, detail="Raise the budget or test fewer ads.")

    @router.get("/__plain_errors/crash")
    async def crash():
        return {}["missing"]

    if not any(getattr(r, "path", "") == "/__plain_errors/raw" for r in app.routes):
        app.include_router(router)
    return TestClient(app, raise_server_exceptions=False)


def test_the_api_answers_with_sentences():
    c = _client()
    r = c.get("/__plain_errors/raw")
    assert r.status_code == 502 and "subcode" not in r.json()["detail"]
    assert c.get("/__plain_errors/readable").json()["detail"] == "Raise the budget or test fewer ads."
    r = c.get("/__plain_errors/crash", headers={"Origin": "https://urisocial.com"})
    assert r.status_code == 500
    assert r.json() == {"detail": SERVER}
