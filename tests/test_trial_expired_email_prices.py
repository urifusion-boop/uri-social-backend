"""The "trial ended" email lists the plans customers can actually buy, read from the stored plans
(subscription_tiers), never prices typed into the template. Regression: it kept quoting
₦15,000 / ₦25,000 / ₦40,000 / ₦80,000 after the Nov 2026 price update."""
import asyncio

from app.services.EmailService import _get_jinja_env
from app.services.NotificationService import NotificationService, _plan_label
from app.services.SubscriptionService import SubscriptionService


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


class _Cursor:
    def __init__(self, docs):
        self.docs = docs

    def sort(self, key, direction):
        self.docs = sorted(self.docs, key=lambda d: d.get(key) or 0, reverse=direction < 0)
        return self

    def __aiter__(self):
        self._it = iter(self.docs)
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration


class _Tiers:
    def __init__(self, docs, broken=False):
        self.docs, self.broken = docs, broken

    def find(self, query):
        if self.broken:
            raise RuntimeError("db down")
        return _Cursor([d for d in self.docs if all(d.get(k) == v for k, v in query.items())])


class _Db:
    def __init__(self, tiers):
        self.tiers = tiers

    def __getitem__(self, name):
        assert name == "subscription_tiers"
        return self.tiers


def _service(docs, broken=False):
    s = NotificationService()
    s._db = _Db(_Tiers(docs, broken))
    return s


def _stored_defaults():
    return [t.dict() for t in SubscriptionService().default_tiers()]


def _render(plans, custom):
    return _get_jinja_env().get_template("trial_expired.html").render(
        user_name="Ada", app_url="https://www.urisocial.com", plans=plans, custom_plan=custom, year="2026")


def test_lists_the_stored_plans_cheapest_first_with_pay_as_you_go():
    plans, custom = _run(_service(_stored_defaults())._current_plans())
    assert [(p["name"], p["price_text"], p["credits"]) for p in plans] == [
        ("Starter", "₦30,000", 45), ("Growth", "₦45,000", 75), ("Pro", "₦75,000", 130), ("Agency", "₦120,000", 220)]
    assert custom == {"price_text": "₦667"}


def test_a_price_change_in_the_stored_plans_reaches_the_email():
    docs = _stored_defaults()
    for d in docs:
        if d["tier_id"] == "pro":
            d["price_ngn_monthly"], d["credits_monthly"] = 80000, 140
    html = _render(*_run(_service(docs)._current_plans()))
    assert "₦80,000/mo · 140 credits" in html and "₦75,000" not in html


def test_inactive_and_duplicate_plans_are_left_out():
    docs = _stored_defaults()
    docs.append({**docs[1], "price_ngn_monthly": 1})          # a second "growth" row
    docs.append({"tier_id": "legacy", "name": "Legacy Plan", "price_ngn_monthly": 9000,
                 "credits_monthly": 10, "is_active": False})
    plans, _ = _run(_service(docs)._current_plans())
    names = [p["name"] for p in plans]
    assert names.count("Growth") == 1 and "Legacy" not in names


def test_falls_back_to_the_code_plans_when_the_store_cant_be_read():
    for svc in (_service([], broken=True), _service([])):
        plans, custom = _run(svc._current_plans())
        assert [p["price"] for p in plans] == [p[2] for p in SubscriptionService.PLANS]
        assert custom == {"price_text": f"₦{SubscriptionService.CUSTOM_PRICE_PER_CREDIT:,}"}


def test_the_email_shows_current_prices_and_none_of_the_old_ones():
    html = _render(*_run(_service(_stored_defaults())._current_plans()))
    for line in ("<strong>Starter</strong> — ₦30,000/mo · 45 credits", "<strong>Agency</strong> — ₦120,000/mo · 220 credits",
                 "<strong>Pay as you go</strong> — ₦667 per credit"):
        assert line in html
    for old in ("₦15,000", "₦25,000", "₦40,000", "₦80,000", "· 20 credits", "· 35 credits", "· 50 credits", "· 100 credits"):
        assert old not in html


def test_the_template_has_no_prices_typed_into_it():
    import pathlib, re
    src = pathlib.Path("app/templates/email/trial_expired.html").read_text()
    assert not re.search(r"₦\s?\d", src)


def test_plan_label():
    assert _plan_label("Starter Plan") == "Starter"
    assert _plan_label("Plan") == "Plan"
    assert _plan_label("Pro") == "Pro"
