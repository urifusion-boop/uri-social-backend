"""Recording what GPT is asked (staging test aid) and the Seedream connector. No network, no credit."""
import asyncio
import base64
import io
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from app.core import ai_models, image_capture, seedream

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20
JPG = b"\xff\xd8\xff" + b"1" * 20


def run(c):
    return asyncio.get_event_loop().run_until_complete(c)


class FakeS3:
    def __init__(self, switch=None):
        self.objects = {}
        if switch is not None:
            self.objects[image_capture.SWITCH_KEY] = json.dumps(switch).encode()

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise KeyError(Key)
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, Bucket, Key, Body, **k):
        self.objects[Key] = Body


@pytest.fixture
def s3(monkeypatch):
    holder = {}

    def use(switch=None):
        holder["s3"] = FakeS3(switch)
        monkeypatch.setattr(image_capture, "_s3", lambda: (holder["s3"], "bucket"))
        image_capture._state.update(at=-1e9, on=False, max=0)
        monkeypatch.setattr(image_capture, "_saved", 0)
        # save in the foreground so the test can look at what was stored
        monkeypatch.setattr(image_capture, "save", lambda snap, resp, sec: snap and image_capture._save(snap, resp, sec))
        return holder["s3"]
    return use


def _on(minutes=30, most=5):
    return {"on": True, "until": (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat(), "max": most}


def _response():
    return SimpleNamespace(data=[SimpleNamespace(b64_json=base64.b64encode(PNG).decode())],
                           usage=SimpleNamespace(model_dump=lambda: {"total_tokens": 10}))


# ── Capture ──────────────────────────────────────────────────────────────────

def test_off_without_a_switch_file(s3):
    s3()
    assert image_capture.snapshot({"prompt": "x", "image": PNG}, "edit") is None


@pytest.mark.parametrize("switch", [
    {"on": False, "until": "2099-01-01T00:00:00+00:00"},
    {"on": True, "until": "2000-01-01T00:00:00+00:00"},            # expired
    {"on": True},                                                  # no end time: off
])
def test_off_when_switched_off_or_expired(s3, switch):
    s3(switch)
    assert image_capture.snapshot({"prompt": "x"}, "generate") is None


def test_reading_the_photos_leaves_them_for_openai(s3):
    s3(_on())
    stream = io.BytesIO(JPG)
    snap = image_capture.snapshot({"prompt": "p", "size": "1024x1536", "quality": "medium",
                                   "image": [("a.png", PNG, "image/png"), stream], "extra": object()}, "edit")
    assert snap["images"] == [PNG, JPG] and stream.read() == JPG          # stream still readable from the start
    assert snap["request"] == {"prompt": "p", "size": "1024x1536", "quality": "medium"}


def test_one_image_given_as_a_tuple(s3):
    s3(_on())
    assert image_capture.snapshot({"prompt": "p", "image": ("a.png", PNG, "image/png")}, "edit")["images"] == [PNG]


def test_the_wrapper_records_request_and_result(s3):
    store = s3(_on())

    class Images:
        def edit(self, **kw):
            return _response()
    wrapped = ai_models._wrap(Images.edit, ai_models.adapt_image_edit, "edit")
    out = wrapped(Images(), model="gpt-image-2", prompt="Poster", size="1024x1536", image=[PNG, JPG])
    assert out.data                                                     # the caller gets OpenAI's answer as before
    [req] = [k for k in store.objects if k.endswith("request.json")]
    meta = json.loads(store.objects[req])
    assert meta["model"] == ai_models.IMAGE_EDIT and meta["quality"] == "medium" and meta["prompt"] == "Poster"
    assert len(meta["inputs"]) == 2 and meta["inputs"][1].endswith(".jpg") and len(meta["outputs"]) == 1
    assert store.objects[meta["outputs"][0]] == PNG and meta["usage"] == {"total_tokens": 10}


def test_async_wrapper_records_too(s3):
    store = s3(_on())

    class Images:
        async def generate(self, **kw):
            return _response()
    wrapped = ai_models._wrap(Images.generate, ai_models.adapt_image_generate, "generate")
    run(wrapped(Images(), model="gpt-image-2", prompt="Fresh", size="1024x1024"))
    meta = json.loads(next(v for k, v in store.objects.items() if k.endswith("request.json")))
    assert meta["endpoint"] == "generate" and meta["inputs"] == []


def test_stops_after_the_cap(s3):
    s3(_on(most=1))

    class Images:
        def generate(self, **kw):
            return _response()
    wrapped = ai_models._wrap(Images.generate, ai_models.adapt_image_generate, "generate")
    wrapped(Images(), model="gpt-image-2", prompt="one")
    assert image_capture.snapshot({"prompt": "two"}, "generate") is None


def test_a_storage_failure_never_reaches_the_caller(s3, monkeypatch):
    store = s3(_on())
    monkeypatch.setattr(store, "put_object", lambda **k: (_ for _ in ()).throw(RuntimeError("S3 down")))

    class Images:
        def generate(self, **kw):
            return _response()
    wrapped = ai_models._wrap(Images.generate, ai_models.adapt_image_generate, "generate")
    assert wrapped(Images(), model="gpt-image-2", prompt="x").data


def test_chat_calls_are_never_recorded(s3):
    s3(_on())
    calls = []

    class Chat:
        def create(self, **kw):
            calls.append(kw)
            return "ok"
    assert ai_models._wrap(Chat.create, ai_models.adapt_chat)(Chat(), model="gpt-4o", messages=[]) == "ok"


# ── Seedream ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("size,want", [("1024x1536", "2:3"), ("1536x1024", "3:2"), ("1024x1024", "1:1"),
                                       ("1080x1350", "4:5"), ("1080x1920", "9:16"), ("auto", "1:1"),
                                       (None, "1:1"), ("1000x1700", "9:16")])
def test_size_becomes_an_aspect_ratio(size, want):
    assert seedream.aspect_of(size) == want


def test_the_request_sent_to_openrouter():
    body = seedream.request_body("Poster", [PNG, JPG], "1024x1536")
    assert body["model"] == seedream.MODEL and body["aspect_ratio"] == "2:3" and body["resolution"] == "1.5K"
    assert body["provider"] == {"data_collection": "deny", "allow_fallbacks": False} and body["watermark"] is False
    urls = [r["image_url"]["url"] for r in body["input_references"]]
    assert urls[0].startswith("data:image/png;base64,") and urls[1].startswith("data:image/jpeg;base64,")
    assert "input_references" not in seedream.request_body("x", [], None)
    assert len(seedream.request_body("x", [PNG] * 14, None)["input_references"]) == 10


def test_expected_cost():
    assert seedream.expected_cost(0) == 0.0211 and seedream.expected_cost(2) == 0.038


def test_generate_returns_the_picture_and_cost():
    def handler(req):
        assert req.headers["Authorization"] == "Bearer k"
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(PNG).decode()}], "usage": {"cost": 0.036}})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    out = run(seedream.generate("Poster", [PNG], "1024x1536", api_key="k", client=client))
    assert out["image"] == PNG and out["cost"] == 0.036


@pytest.mark.parametrize("status,body", [(402, {"error": "no credit"}), (200, {"data": []})])
def test_generate_failures_are_explained(status, body):
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(status, json=body)))
    with pytest.raises(seedream.SeedreamError):
        run(seedream.generate("x", api_key="k", client=client))


def test_no_key_no_call(monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "", raising=False)
    with pytest.raises(seedream.SeedreamError):
        run(seedream.generate("x"))


def test_each_environment_reads_its_own_key_and_others_read_none(monkeypatch):
    from app.core import seedream
    from app.core.config import settings
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY_PARAM", "", raising=False)
    for env, want in (("development", "/uri/social-backend/dev/OPENROUTER_API_KEY"),
                      ("production", "/uri/social-backend/prod/OPENROUTER_API_KEY"), ("", "")):
        monkeypatch.setenv("APP_ENV", env)
        assert seedream.key_param() == want


def test_no_key_stored_on_prod_means_gpt_only(monkeypatch):
    from app.core import image_engine, seedream
    from app.core.config import settings
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "", raising=False)
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY_PARAM", "", raising=False)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setitem(seedream._KEY_CACHE, "at", 0)
    def missing(name):
        raise Exception("ParameterNotFound: " + name)
    monkeypatch.setattr(seedream, "_read_param", missing)
    assert seedream.key_now() == "" and not image_engine.seedream_is_main()
