"""
Shared fixtures for Uri Social API tests.
"""

import asyncio
import os

import pytest
import httpx
from tests.config import BASE_URL, TEST_EMAIL, TEST_PASSWORD, TEST_FIRST, TEST_LAST

# Tests that use the `client` fixture call a running API (tests/config.py BASE_URL).
# They run only when TEST_API_URL points at one; otherwise they are skipped with that reason
# instead of failing on a connection error. (A test whose `client` is a parametrize argument
# is not one of them.)
LIVE_API = bool(os.getenv("TEST_API_URL"))


def pytest_collection_modifyitems(config, items):
    if LIVE_API:
        return
    skip_live = pytest.mark.skip(reason="needs a running API: set TEST_API_URL to run it")
    for item in items:
        if "client" not in getattr(item, "fixturenames", ()):
            continue
        callspec = getattr(item, "callspec", None)
        if callspec is not None and "client" in callspec.params:
            continue
        item.add_marker(skip_live)


@pytest.fixture(autouse=True)
def _event_loop_for_sync_tests():
    """Many sync tests call asyncio.get_event_loop(). pytest-asyncio's async tests leave
    none set behind them, which failed those sync tests only when run after one."""
    try:
        loop = asyncio.get_event_loop_policy().get_event_loop()
        if loop.is_closed():
            raise RuntimeError
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())
    yield


@pytest.fixture(scope="session")
def client():
    with httpx.Client(base_url=BASE_URL, timeout=30) as c:
        yield c


@pytest.fixture(scope="session")
def auth_token(client):
    """Sign up (or log in if already exists) and return a JWT."""
    r = client.post("/auth/signup", json={
        "email": TEST_EMAIL,
        "password": TEST_PASSWORD,
        "first_name": TEST_FIRST,
        "last_name": TEST_LAST,
    })
    if r.status_code == 409:
        r = client.post("/auth/login", json={
            "email": TEST_EMAIL,
            "password": TEST_PASSWORD,
        })
    assert r.status_code == 200, f"Auth failed during test setup: {r.text}"
    return r.json()["responseData"]["accessToken"]


@pytest.fixture(scope="session")
def auth_headers(auth_token):
    return {"Authorization": f"Bearer {auth_token}"}


@pytest.fixture(scope="session")
def brand_profile(client, auth_headers):
    """Seed a minimal brand profile for the test user so content generation works."""
    r = client.post(
        "/social-media/brand-profile",
        json={
            "brand_name": "QA Test Brand",
            "industry": "technology",
            "brand_colors": ["#C2185B", "#F5F5F0"],
            "brand_voice": "professional",
            "tagline": "QA test tagline",
        },
        headers=auth_headers,
    )
    assert r.status_code == 200, f"Brand profile setup failed: {r.text}"
    return r.json()


@pytest.fixture(autouse=True)
def _no_real_embeddings_in_tests(monkeypatch):
    """Tests must never make real external API calls or spend real money.
    A fast, deterministic fake stands in for AIService.create_embedding
    everywhere (derived from a hash of the input text, so the same text
    always gets the same fake vector) — a test that needs a specific,
    controlled vector or wants to simulate a failure just monkeypatches
    this again itself, which simply overrides it for that one test."""
    import hashlib

    from app.services.AIService import AIService

    async def _fake_create_embedding(request):
        h = hashlib.sha256((request.input or "").encode()).digest()
        vec = [(b / 255.0) * 2 - 1 for b in h[:16]]
        data = type("_Embedding", (), {"embedding": vec})()
        return type("_EmbeddingResponse", (), {"data": [data]})()

    monkeypatch.setattr(AIService, "create_embedding", _fake_create_embedding)


@pytest.fixture(autouse=True)
def _onebox_off_for_other_inbox_tests(request, monkeypatch):
    """Onebox gating needs a real database's atomic updates; the other inbox suites run
    against a hand-rolled fake and test their own features. test_inbox_onebox.py turns
    it on."""
    name = request.module.__name__
    if name.startswith("tests.test_inbox") and name != "tests.test_inbox_onebox":
        from app.agents.inbox import onebox
        monkeypatch.setattr(onebox, "ENFORCE", False)


@pytest.fixture(autouse=True)
def _no_payment_fee_unless_asked(request, monkeypatch):
    """Shops add the payment fees to the customer's price by default. Tests about payments, refunds and stock check
    their sums against the item prices, so they run as a shop that pays the fees itself; tests marked `payment_fee`
    get the real default."""
    if request.node.get_closest_marker("payment_fee"):
        return
    from app.agents.orders import service

    async def none(*_args, **_kwargs):
        return None
    monkeypatch.setattr(service, "_fee_rule", none)


def pytest_configure(config):
    config.addinivalue_line("markers", "payment_fee: run with the shop's real payment fee setting")
    config.addinivalue_line("markers", "rider_at_payment: let a payment book its rider in the background")


@pytest.fixture(autouse=True)
def _no_rider_booked_in_the_background(request, monkeypatch):
    """A payment books its rider in the background in the app. Tests book on purpose instead, through
    `auto.paid_now` or the sweep, unless they're marked `rider_at_payment` to check that very step."""
    if request.node.get_closest_marker("rider_at_payment"):
        return
    from app.agents.delivery import auto
    monkeypatch.setattr(auto, "right_away", lambda db, order_id: None)
