"""Admin Image test page (app/image_lab): same request to GPT and Seedream, saved, judged, tallied.
The models and S3 are stand-ins; nothing here calls OpenAI or OpenRouter."""
import asyncio
import io

import pytest

mongomock_motor = pytest.importorskip("mongomock_motor")

from fastapi import HTTPException, UploadFile

from app.core import seedream
from app.core.config import settings
from app.image_lab import router as lab_router
from app.image_lab import service

ADMIN = {"claims": {"email": "admin@urisocial.com"}}


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def fresh_db():
    return mongomock_motor.AsyncMongoMockClient()["image_lab_test"]


@pytest.fixture
def fakes(monkeypatch):
    calls = {"gpt": [], "seedream": [], "uploads": []}

    async def gpt(prompt, images, size):
        calls["gpt"].append((prompt, list(images), size))
        return {"image": b"GPT", "cost": 0.047, "seconds": 9.1, "model": "gpt-image-x"}

    async def sd(prompt, images, size):
        calls["seedream"].append((prompt, list(images), size))
        return {"image": b"SD", "cost": 0.0295, "seconds": 22.4, "model": seedream.MODEL}

    async def upload(data, folder):
        calls["uploads"].append((data, folder))
        return f"https://bucket/{folder}/{len(calls['uploads'])}.png"

    async def key():
        return "sk-test"

    monkeypatch.setattr(service, "_run_gpt", gpt)
    monkeypatch.setattr(service, "_run_seedream", sd)
    monkeypatch.setattr(service, "_upload", upload)
    monkeypatch.setattr(seedream, "resolve_key", key)
    return calls


def test_both_models_get_exactly_the_same_request(fakes):
    db = fresh_db()
    out = run(service.run(db, prompt="A bottle on a table", size="1024x1536", engines=["seedream", "gpt"],
                          images=[b"ref1", b"ref2"], by="a@x"))
    assert fakes["gpt"] == fakes["seedream"] == [("A bottle on a table", [b"ref1", b"ref2"], "1024x1536")]
    assert out["engines"] == ["gpt", "seedream"]
    assert out["results"]["gpt"]["cost"] == 0.047 and out["results"]["seedream"]["seconds"] == 22.4
    assert len(out["references"]) == 2 and out["verdict"] is None
    saved = run(service.recent(db))
    assert saved[0]["id"] == out["id"] and saved[0]["by"] == "a@x"


def test_one_model_only_spends_nothing_on_the_other(fakes):
    db = fresh_db()
    out = run(service.run(db, prompt="x", size="1024x1024", engines=["seedream"], images=[], by="a"))
    assert fakes["gpt"] == [] and list(out["results"]) == ["seedream"]


def test_a_failed_model_still_saves_the_other_picture(fakes, monkeypatch):
    async def broken(*a):
        raise RuntimeError("OpenAI said 500")
    monkeypatch.setattr(service, "_run_gpt", broken)
    db = fresh_db()
    out = run(service.run(db, prompt="x", size="1024x1024", engines=["gpt", "seedream"], images=[], by="a"))
    assert out["results"]["gpt"] == {"error": "OpenAI said 500"}
    assert out["results"]["seedream"]["url"]


@pytest.mark.parametrize("kw,msg", [
    ({"prompt": "  "}, "Write what"),
    ({"prompt": "x" * 9000}, "too long"),
    ({"size": "800x800"}, "shape"),
    ({"engines": []}, "Pick GPT"),
    ({"engines": ["dalle"]}, "Pick GPT"),
    ({"images": [b"1"] * 5}, "at most 4"),
    ({"images": [b"1" * (8 * 1024 * 1024 + 1)]}, "8 MB"),
])
def test_bad_requests_are_refused_before_any_model_is_called(fakes, kw, msg):
    args = dict(prompt="x", size="1024x1024", engines=["gpt", "seedream"], images=[], by="a")
    args.update(kw)
    with pytest.raises(service.LabError, match=msg):
        run(service.run(fresh_db(), **args))
    assert fakes["gpt"] == [] and fakes["seedream"] == []


def test_daily_limit_stops_runs(fakes, monkeypatch):
    monkeypatch.setattr(settings, "IMAGE_LAB_DAILY_LIMIT", 2)
    db = fresh_db()
    for _ in range(2):
        run(service.run(db, prompt="x", size="1024x1024", engines=["gpt"], images=[], by="a"))
    with pytest.raises(service.LabError, match="used up"):
        run(service.run(db, prompt="x", size="1024x1024", engines=["gpt"], images=[], by="a"))
    assert len(fakes["gpt"]) == 2


def test_seedream_without_a_key_is_refused(fakes, monkeypatch):
    async def none():
        return ""
    monkeypatch.setattr(seedream, "resolve_key", none)
    with pytest.raises(service.LabError, match="isn't set up"):
        run(service.run(fresh_db(), prompt="x", size="1024x1024", engines=["seedream"], images=[], by="a"))
    out = run(service.run(fresh_db(), prompt="x", size="1024x1024", engines=["gpt"], images=[], by="a"))
    assert out["results"]["gpt"]["url"]


def test_verdicts_build_the_tally(fakes):
    db = fresh_db()
    ids = [run(service.run(db, prompt="x", size="1024x1024", engines=["gpt", "seedream"], images=[], by="a"))["id"]
           for _ in range(3)]
    run(service.set_verdict(db, ids[0], "gpt", "a"))
    run(service.set_verdict(db, ids[1], "seedream", "a"))
    run(service.set_verdict(db, ids[2], "same", "a"))
    run(service.set_verdict(db, ids[2], "gpt", "a"))  # changing your mind replaces the verdict
    t = run(service.tally(db))
    assert (t["gpt"], t["seedream"], t["same"], t["judged"], t["both_runs"]) == (2, 1, 0, 3, 3)
    assert t["gpt_cost"] == pytest.approx(0.141) and t["seedream_cost"] == pytest.approx(0.0885)


def test_verdict_checks(fakes):
    db = fresh_db()
    rid = run(service.run(db, prompt="x", size="1024x1024", engines=["gpt"], images=[], by="a"))["id"]
    with pytest.raises(service.LabError):
        run(service.set_verdict(db, rid, "dalle", "a"))
    with pytest.raises(service.LabError, match="no picture"):
        run(service.set_verdict(db, rid, "seedream", "a"))
    assert run(service.set_verdict(db, "nope", "gpt", "a")) is None
    assert run(service.tally(db))["both_runs"] == 0  # one-model tests never count


def test_gpt_cost_from_usage():
    usage = {"input_tokens": 700, "input_tokens_details": {"text_tokens": 600, "image_tokens": 100},
             "output_tokens": 1449}
    assert service.gpt_cost(usage) == round((600 * 5 + 100 * 8 + 1449 * 30) / 1e6, 4)
    assert service.gpt_cost({"input_tokens": 678, "output_tokens": 1449}) == round((678 * 5 + 1449 * 30) / 1e6, 4)
    assert service.gpt_cost(None) is None


def test_router_runs_and_judges(fakes):
    db = fresh_db()
    up = UploadFile(file=io.BytesIO(b"png-bytes"), filename="p.png", headers={"content-type": "image/png"})
    out = run(lab_router.run_test(prompt="A cake", size="1024x1024", engines="gpt, seedream", images=[up],
                                  admin_user=ADMIN, db=db))
    assert fakes["gpt"][0][1] == [b"png-bytes"] and out["run"]["by"] == "admin@urisocial.com"
    assert out["status"]["used_today"] == 1 and out["status"]["seedream_ready"] is True
    j = run(lab_router.judge(out["run"]["id"], lab_router.VerdictBody(verdict="seedream"), admin_user=ADMIN, db=db))
    assert j["tally"]["seedream"] == 1
    ov = run(lab_router.overview(admin_user=ADMIN, db=db))
    assert ov["runs"][0]["verdict"] == "seedream"


def test_router_refuses_wrong_file_types_and_bad_input(fakes):
    db = fresh_db()
    gif = UploadFile(file=io.BytesIO(b"g"), filename="a.gif", headers={"content-type": "image/gif"})
    with pytest.raises(HTTPException) as e:
        run(lab_router.run_test(prompt="x", size="1024x1024", engines="gpt", images=[gif], admin_user=ADMIN, db=db))
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        run(lab_router.run_test(prompt="", size="1024x1024", engines="gpt", images=None, admin_user=ADMIN, db=db))
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        run(lab_router.judge("missing", lab_router.VerdictBody(verdict="gpt"), admin_user=ADMIN, db=db))
    assert e.value.status_code == 404


def test_key_comes_from_setting_then_ssm_and_is_cached(monkeypatch):
    seedream._KEY_CACHE.update(value="", at=0.0)
    reads = []
    monkeypatch.setattr(seedream, "_read_param", lambda name: reads.append(name) or "sk-from-ssm")
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "sk-direct")
    assert run(seedream.resolve_key()) == "sk-direct" and reads == []
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "")
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY_PARAM", "")
    monkeypatch.setenv("APP_ENV", "development")
    assert run(seedream.resolve_key()) == "sk-from-ssm"
    assert run(seedream.resolve_key()) == "sk-from-ssm"
    assert reads == ["/uri/social-backend/dev/OPENROUTER_API_KEY"]  # read once, then cached
    seedream._KEY_CACHE.update(value="", at=0.0)


def test_no_key_anywhere_on_prod_means_seedream_is_off(monkeypatch):
    seedream._KEY_CACHE.update(value="", at=0.0)
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "")
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY_PARAM", "")
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setattr(seedream, "_read_param", lambda name: pytest.fail("must not read SSM"))
    assert run(seedream.resolve_key()) == ""


def test_unreadable_parameter_means_seedream_is_off(monkeypatch):
    seedream._KEY_CACHE.update(value="", at=0.0)
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "")
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY_PARAM", "/x/OPENROUTER_API_KEY")

    def boom(name):
        raise RuntimeError("ParameterNotFound")
    monkeypatch.setattr(seedream, "_read_param", boom)
    assert run(seedream.resolve_key()) == ""
    seedream._KEY_CACHE.update(value="", at=0.0)
