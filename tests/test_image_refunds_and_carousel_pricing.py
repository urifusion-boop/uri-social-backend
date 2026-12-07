"""Failed images give their credits back automatically; carousels cost 1 credit per slide.

Prod, 7 Dec 2026: a 3-slide carousel for Facebook + Instagram was charged 2 credits
(per platform, not per slide) and every image was then lost to a worker crash, with
no refund.
"""
from datetime import datetime, timedelta

import pytest

mongomock_motor = pytest.importorskip("mongomock_motor")

from app.agents.social_media_manager.services.stuck_image_sweeper import refund_failed_images
from app.services.CreditService import carousel_credit_cost

NOW = datetime(2026, 12, 7, 12, 0, 0)
CREATED = NOW - timedelta(hours=1)


class FakeWallet:
    def __init__(self, ok=True):
        self.calls = []
        self.ok = ok

    async def refund_credit(self, **kw):
        self.calls.append(kw)
        return self.ok

    async def refund_trial_credit(self, **kw):
        self.calls.append(kw)
        return self.ok


def _slide(url=None, failed=False):
    return {"image_url": url, "image_failed": failed}


def _carousel(draft_id, request_id, slides, user="u1", **kw):
    d = {"id": draft_id, "request_id": request_id, "user_id": user, "post_type": "carousel",
         "has_image": True, "image_failed": False, "slides": slides, "created_at": CREATED}
    d.update(kw)
    return d


def _post(draft_id, request_id, url=None, failed=False, user="u1"):
    return {"id": draft_id, "request_id": request_id, "user_id": user, "post_type": "feed",
            "has_image": True, "image_url": url, "image_failed": failed, "created_at": CREATED}


def _charge(request_id, amount, user="u1", wallet=None):
    t = {"user_id": user, "campaign_id": request_id, "type": "deduction", "reason": "campaign_generation",
         "amount": -amount, "created_at": CREATED}
    if wallet:
        t["wallet"] = wallet
    return t


@pytest.fixture
def db():
    return mongomock_motor.AsyncMongoMockClient()["image_refund_test"]


async def _run(db, paid=None, trial=None):
    paid = paid or FakeWallet()
    trial = trial or FakeWallet()
    result = await refund_failed_images(db, now=NOW, credit_service=paid, trial_service=trial)
    return result, paid, trial


# ---------------------------------------------------------------- pricing

def test_carousel_costs_one_credit_per_slide_not_per_platform():
    drafts = [{"slides": [{}, {}, {}]}, {"slides": [{}, {}, {}]}]  # 3 slides, 2 platforms
    assert carousel_credit_cost(drafts, requested_slides=3) == 3
    assert carousel_credit_cost([{"slides": [{}] * 5}], requested_slides=3) == 5  # what was generated
    assert carousel_credit_cost([], requested_slides=4) == 4
    assert carousel_credit_cost(None, requested_slides=0) == 1


# ---------------------------------------------------------------- refunds

@pytest.mark.asyncio
async def test_the_prod_case_refunds_what_was_charged_and_no_more(db):
    # Charged 2 under the old per-platform rule; all 6 images (3 slides x 2 platforms) failed.
    failed = [_slide(failed=True)] * 3
    await db["content_drafts"].insert_many([
        _carousel("fb", "req-1", failed, platform="facebook", image_failed=True),
        _carousel("ig", "req-1", failed, platform="instagram", image_failed=True),
    ])
    await db["credit_transactions"].insert_one(_charge("req-1", 2))
    result, paid, trial = await _run(db)
    assert result == {"requests": 1, "credits": 2}
    assert len(paid.calls) == 2 and not trial.calls
    assert all(c["user_id"] == "u1" and c["campaign_id"] == "req-1" and c["amount"] == 1 for c in paid.calls)


@pytest.mark.asyncio
async def test_a_slide_that_failed_on_one_platform_is_refunded_once(db):
    await db["content_drafts"].insert_many([
        _carousel("fb", "req-2", [_slide("a"), _slide("b"), _slide("c")]),
        _carousel("ig", "req-2", [_slide("a"), _slide(failed=True), _slide("c")]),
    ])
    await db["credit_transactions"].insert_one(_charge("req-2", 3, wallet="paid"))
    result, paid, _ = await _run(db)
    assert result == {"requests": 1, "credits": 1}
    assert "slide 1" in paid.calls[0]["notes"]


@pytest.mark.asyncio
async def test_running_again_never_refunds_twice(db):
    await db["content_drafts"].insert_one(_carousel("c", "req-3", [_slide(failed=True), _slide(failed=True)]))
    await db["credit_transactions"].insert_one(_charge("req-3", 2))
    assert (await _run(db))[0] == {"requests": 1, "credits": 2}
    assert (await _run(db))[0] == {"requests": 0, "credits": 0}


@pytest.mark.asyncio
async def test_post_refunds_its_one_credit_if_any_platform_image_failed(db):
    await db["content_drafts"].insert_many([
        _post("p1", "req-4", url="https://img/ok.png"),
        _post("p2", "req-4", failed=True),
        _post("p3", "req-5", url="https://img/ok.png"),  # nothing failed
    ])
    await db["credit_transactions"].insert_many([_charge("req-4", 1), _charge("req-5", 1)])
    result, paid, _ = await _run(db)
    assert result == {"requests": 1, "credits": 1}
    assert paid.calls[0]["campaign_id"] == "req-4"


@pytest.mark.asyncio
async def test_trial_charges_go_back_to_the_trial_wallet(db):
    await db["content_drafts"].insert_one(_post("p", "req-6", failed=True))
    await db["credit_transactions"].insert_one(_charge("req-6", 1, wallet="trial"))
    result, paid, trial = await _run(db)
    assert result["credits"] == 1 and len(trial.calls) == 1 and not paid.calls


@pytest.mark.asyncio
async def test_old_charges_without_a_wallet_use_the_trial_dates(db):
    await db["content_drafts"].insert_one(_post("p", "req-7", failed=True))
    await db["credit_transactions"].insert_one(_charge("req-7", 1))
    await db["user_trials"].insert_one({"user_id": "u1", "trial_end_date": NOW + timedelta(days=1)})
    _, paid, trial = await _run(db)
    assert len(trial.calls) == 1 and not paid.calls


@pytest.mark.asyncio
async def test_uncharged_requests_get_nothing(db):
    # SDK / API-key generations aren't charged to a wallet, so there's no deduction.
    await db["content_drafts"].insert_one(_post("p", "req-8", failed=True))
    result, paid, trial = await _run(db)
    assert result == {"requests": 0, "credits": 0} and not paid.calls and not trial.calls


@pytest.mark.asyncio
async def test_a_refund_that_fails_is_retried_next_run(db):
    await db["content_drafts"].insert_one(_post("p", "req-9", failed=True))
    await db["credit_transactions"].insert_one(_charge("req-9", 1))
    result, _, _ = await _run(db, paid=FakeWallet(ok=False))
    assert result["credits"] == 0
    result, paid, _ = await _run(db)
    assert result["credits"] == 1 and len(paid.calls) == 1


@pytest.mark.asyncio
async def test_old_drafts_are_ignored(db):
    old = _post("p", "req-10", failed=True)
    old["created_at"] = NOW - timedelta(days=30)
    await db["content_drafts"].insert_one(old)
    await db["credit_transactions"].insert_one(_charge("req-10", 1))
    assert (await _run(db))[0] == {"requests": 0, "credits": 0}


@pytest.mark.asyncio
async def test_refund_records_say_which_wallet_and_why(db):
    """The real CreditService writes the wallet and the note on the refund record."""
    from app.services.CreditService import CreditService
    svc = CreditService()
    svc._db = db  # the db property uses _db when it's set
    await db["user_credits"].insert_one({"user_id": "u1", "subscription_credits": 5, "bonus_credits": 0, "credits_used": 1})
    assert await svc.refund_credit(user_id="u1", campaign_id="req-x", reason="refund", amount=1, notes="why")
    t = await db["credit_transactions"].find_one({"type": "refund"})
    assert t["wallet"] == "paid" and t["notes"] == "why" and t["amount"] == 1
