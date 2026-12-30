"""Admin Image test page (app/image_lab): same request to GPT and Seedream, saved, judged, tallied.
The models and S3 are stand-ins; nothing here calls OpenAI or OpenRouter."""
import asyncio
import io

import pytest

mongomock_motor = pytest.importorskip("mongomock_motor")

from fastapi import HTTPException, UploadFile

from app.core import image_twin, seedream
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
    monkeypatch.setattr(image_twin, "read_switch", lambda: {"on": False, "until": None, "max": 0})
    monkeypatch.setattr(image_twin, "pending_runs", lambda known: [])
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


def test_no_key_stored_on_prod_means_seedream_is_off(monkeypatch):
    seedream._KEY_CACHE.update(value="", at=0.0)
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "")
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY_PARAM", "")
    monkeypatch.setenv("APP_ENV", "production")
    asked = []

    def not_stored(name):
        asked.append(name)
        raise Exception("ParameterNotFound")
    monkeypatch.setattr(seedream, "_read_param", not_stored)
    assert run(seedream.resolve_key()) == "" and asked == ["/uri/social-backend/prod/OPENROUTER_API_KEY"]


def test_unreadable_parameter_means_seedream_is_off(monkeypatch):
    seedream._KEY_CACHE.update(value="", at=0.0)
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "")
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY_PARAM", "/x/OPENROUTER_API_KEY")

    def boom(name):
        raise RuntimeError("ParameterNotFound")
    monkeypatch.setattr(seedream, "_read_param", boom)
    assert run(seedream.resolve_key()) == ""
    seedream._KEY_CACHE.update(value="", at=0.0)



# ── Twin mode: pictures made in the app are also made by Seedream, with the very same request ──

class _Img:
    def __init__(self, b64):
        self.b64_json = b64


class _Resp:
    def __init__(self, b64="R1BU"):          # "GPT"
        self.data = [_Img(b64)]
        self.usage = {"input_tokens": 100, "output_tokens": 1000, "input_tokens_details": {"text_tokens": 100, "image_tokens": 0}}


@pytest.fixture
def twin_on(monkeypatch):
    monkeypatch.setattr(image_twin, "_switch_on", lambda: True)
    monkeypatch.setattr(image_twin, "_state", {"at": 0, "on": True, "max": 2, "until": None})
    monkeypatch.setattr(image_twin, "_twinned", 0)


def test_twin_takes_the_exact_request_the_app_sent(twin_on):
    snap = image_twin.snapshot({"model": "m", "prompt": "Brand playbook prompt", "size": "1024x1024",
                                "quality": "medium", "image": [("a.png", b"PRODUCT", "image/png"), io.BytesIO(b"LOGO")]},
                               "edit")
    assert snap["prompt"] == "Brand playbook prompt" and snap["size"] == "1024x1024"
    assert snap["images"] == [b"PRODUCT", b"LOGO"] and snap["endpoint"] == "edit"


def test_twin_skips_masked_edits_its_own_tests_and_when_off(twin_on, monkeypatch):
    assert image_twin.snapshot({"prompt": "erase logo", "image": b"X", "mask": b"M"}, "edit") is None
    token = image_twin.skip.set(True)
    try:
        assert image_twin.snapshot({"prompt": "p"}, "generate") is None
    finally:
        image_twin.skip.reset(token)
    monkeypatch.setattr(image_twin, "_switch_on", lambda: False)
    assert image_twin.snapshot({"prompt": "p"}, "generate") is None


def test_twin_stops_at_its_limit(twin_on, monkeypatch):
    started = []
    monkeypatch.setattr(image_twin.threading, "Thread", lambda target, daemon: type("T", (), {"start": lambda self: started.append(1)})())
    for _ in range(3):
        image_twin.save({"prompt": "p", "size": "1024x1024", "images": [], "endpoint": "generate"}, _Resp(), 1.0)
    assert len(started) == 2


def test_twin_saves_both_pictures_as_one_run(monkeypatch):
    put = {}
    uploads = []

    async def upload(data, folder):
        uploads.append(data)
        return f"https://bucket/{folder}/{len(uploads)}.png"

    async def gen(prompt, images, size):
        assert prompt == "Brand prompt" and images == [b"PRODUCT"] and size == "1024x1536"
        return {"image": b"SD", "cost": 0.028, "seconds": 20.0}

    class S3:
        def put_object(self, Bucket, Key, Body, ContentType):
            put[Key] = Body

    import app.utils.s3_upload as s3u
    monkeypatch.setattr(s3u, "upload_bytes", upload)
    monkeypatch.setattr(seedream, "generate", gen)
    monkeypatch.setattr(image_twin, "_s3", lambda: (S3(), "bucket"))
    run(image_twin._twin({"prompt": "Brand prompt", "size": "1024x1536", "images": [b"PRODUCT"],
                          "endpoint": "edit", "model": "sunburst", "quality": "medium"}, _Resp(), 12.3))
    (key, body), = put.items()
    import json
    doc = json.loads(body)
    assert key.startswith(image_twin.RUNS) and doc["source"] == "app" and doc["prompt"] == "Brand prompt"
    assert uploads[0] == b"GPT" and b"SD" in uploads and b"PRODUCT" in uploads
    assert doc["results"]["gpt"]["seconds"] == 12.3 and doc["results"]["seedream"]["cost"] == round(0.028 * 1.055, 4)


def test_twin_runs_join_the_list_without_using_up_the_daily_tests(fakes, monkeypatch):
    db = fresh_db()
    twin_doc = {"id": "app-1", "at": "2026-12-15T10:00:00+00:00", "by": "app", "source": "app", "prompt": "p",
                "size": "1024x1024", "engines": ["gpt", "seedream"], "references": [], "verdict": None,
                "results": {"gpt": {"url": "u1", "cost": 0.04}, "seedream": {"url": "u2", "cost": 0.02}}}
    monkeypatch.setattr(image_twin, "pending_runs", lambda known: [] if "app-1" in known else [dict(twin_doc)])
    out = run(lab_router.overview(admin_user=ADMIN, db=db))
    run(lab_router.overview(admin_user=ADMIN, db=db))
    assert [r["id"] for r in out["runs"]] == ["app-1"]
    assert run(db[service.COLLECTION].count_documents({})) == 1
    assert out["status"]["used_today"] == 0 and out["status"]["tally"]["both_runs"] == 1


def test_twin_switch_needs_seedream_and_a_known_length(fakes, monkeypatch):
    written = []
    monkeypatch.setattr(image_twin, "write_switch", lambda on, until, most, by: written.append((on, most, by)))
    out = run(lab_router.twin(lab_router.TwinBody(minutes=30), admin_user=ADMIN))
    assert written == [(True, service.TWIN_MAX, "admin@urisocial.com")] and "twin" in out
    with pytest.raises(HTTPException):
        run(lab_router.twin(lab_router.TwinBody(minutes=7), admin_user=ADMIN))

    async def nokey():
        return ""
    monkeypatch.setattr(seedream, "resolve_key", nokey)
    with pytest.raises(HTTPException):
        run(lab_router.twin(lab_router.TwinBody(minutes=30), admin_user=ADMIN))


# ── Finished look: GPT's final picture (logo on) against Seedream's, given the same logo the same way ──

def _png(w, h, colour=(200, 30, 90)):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), colour).save(buf, format="PNG")
    return buf.getvalue()


def test_seedream_keeps_its_whole_picture_and_gets_the_apps_own_logo_step(monkeypatch):
    from app.agents.social_media_manager.services.image_content_service import ImageContentService as ICS
    seen = {}

    def overlay(b64, logo_url, position, logo_size, return_geometry=False, platform=None):
        seen.update(logo=logo_url, position=position, size=logo_size, platform=platform)
        return b64, {"x": 1, "y": 1, "width": 10, "height": 10}

    monkeypatch.setattr(ICS, "_overlay_logo", staticmethod(overlay))
    out, logo = image_twin.finish_like_gpt(_png(1344, 1680), "https://logo.png", "top_left", "medium")
    assert logo and seen == {"logo": "https://logo.png", "position": "top_left", "size": "medium", "platform": None}
    image_twin.finish_like_gpt(_png(1080, 1920), "https://logo.png", "top_left", "medium", "tiktok")
    assert seen["platform"] == "tiktok"                 # same TikTok spot as the GPT picture
    assert image_twin._dims(out) == (1344, 1680)       # nothing cut off or squeezed
    out, logo = image_twin.finish_like_gpt(_png(1024, 1536), "", "bottom_right", "small")
    assert not logo and image_twin._dims(out) == (1024, 1536)


def test_seedream_is_asked_for_the_same_shape_gpt_was():
    assert image_twin.ask_size("1088x1360") == "1088x1360"          # Instagram 4:5, not portrait 2:3
    assert seedream.aspect_of(image_twin.ask_size("1088x1360")) == "4:5"
    assert image_twin.ask_size(None) == "1024x1536" and image_twin.ask_size("auto") == "1024x1536"


def test_finished_run_compares_the_final_pictures(monkeypatch):
    import base64
    import json
    from app.agents.social_media_manager.services.image_content_service import ImageContentService as ICS
    final = _png(1080, 1350, (10, 10, 10))
    written, uploads = [], []

    async def upload(data, folder):
        uploads.append(data)
        return f"https://bucket/{folder}/{len(uploads)}.png"

    async def gen(prompt, images, size):
        assert prompt == "Playbook prompt" and images == [b"PRODUCT"]
        return {"image": _png(1024, 1536), "cost": 0.028, "seconds": 20.0}

    monkeypatch.setattr(ICS, "_overlay_logo", staticmethod(lambda b64, *a, **k: (b64, {"x": 0, "y": 0, "width": 5, "height": 5})))
    import app.utils.s3_upload as s3u
    monkeypatch.setattr(s3u, "upload_bytes", upload)
    monkeypatch.setattr(seedream, "generate", gen)
    monkeypatch.setattr(image_twin, "_write_run", written.append)
    result = {"status": True, "responseData": {
        "image_url": "data:image/png;base64," + base64.b64encode(final).decode(),
        "logo_placement": {"x": 0, "y": 0, "width": 5, "height": 5, "position": "top_right", "logo_size": "large"}}}
    snap = {"prompt": "Playbook prompt", "size": "1024x1536", "images": [b"PRODUCT"], "endpoint": "edit",
            "model": "sunburst", "quality": "medium"}
    run(image_twin._finished((snap, _Resp(), 15.0), result, {"logo_url": "https://logo.png"}))
    (doc,) = written
    assert doc["stage"] == "finished" and uploads[0] == final
    assert doc["results"]["gpt"]["logo"] and doc["results"]["seedream"]["logo"]
    assert doc["logo"] == {"url": "https://logo.png", "position": "top_right", "size": "large"}
    assert image_twin._dims(uploads[1]) == (1024, 1536)    # Seedream's own size, uncut
    assert doc["results"]["gpt"]["dimensions"] == "1080x1350" and doc["results"]["seedream"]["dimensions"] == "1024x1536"
    json.dumps(doc)


def test_picture_step_is_followed_once_and_its_gpt_call_not_twinned_raw(monkeypatch):
    from app.agents.social_media_manager.services.image_content_service import ImageContentService as ICS
    started, raw = [], []

    async def fake_platform(platform, content, seed_content, brand_context=None, **kw):
        # what the GPT wrapper does inside the real step
        image_twin.save({"prompt": "p", "size": "1024x1536", "images": [], "endpoint": "generate"}, _Resp(), 3.0)
        return {"status": True, "responseData": {"image_url": "x"}}

    monkeypatch.setattr(ICS, "_generate_platform_image", staticmethod(fake_platform))
    monkeypatch.setattr(image_twin, "_switch_on", lambda: True)
    monkeypatch.setattr(image_twin, "_state", {"at": 0, "on": True, "max": 5, "until": None})
    monkeypatch.setattr(image_twin, "_twinned", 0)
    monkeypatch.setattr(image_twin, "_start_finished", lambda call, result, brand: started.append((call, brand)))
    monkeypatch.setattr(image_twin.threading, "Thread", lambda target, daemon: raw.append(1))
    image_twin.wrap_platform_images()
    out = run(ICS._generate_platform_image("instagram", "c", "s", {"logo_url": "L"}))
    assert out["status"] and raw == [] and len(started) == 1 and started[0][1] == {"logo_url": "L", "_twin_platform": "instagram"}
    image_twin.wrap_platform_images()  # a second install doesn't wrap twice
    run(ICS._generate_platform_image("instagram", "c", "s", brand_context={"logo_url": "M"}))
    assert len(started) == 2 and started[1][1] == {"logo_url": "M", "_twin_platform": "instagram"}
