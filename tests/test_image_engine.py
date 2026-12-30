"""Seedream as the main image model with GPT as the automatic backup (app/core/image_engine.py),
against fakes for both: no OpenRouter or OpenAI credit is used."""
import asyncio
import base64
import io

import pytest
from PIL import Image

from app.core import ai_models, image_capture, image_engine, image_twin, seedream


def _png(w=1344, h=1680, colour=(200, 30, 90)):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), colour).save(buf, "PNG")
    return buf.getvalue()


class _GptResp:
    def __init__(self):
        self.data = [type("D", (), {"b64_json": "R1BU"})()]


@pytest.fixture
def world(monkeypatch):
    calls = {"seedream": [], "gpt": [], "records": [], "alerts": 0}
    state = {"main": "seedream", "fail": None}

    def fake_seedream(prompt, images=None, size=None, **kw):
        calls["seedream"].append({"prompt": prompt, "images": images, "size": size})
        if state["fail"]:
            raise state["fail"]
        return {"image": _png(), "cost": 0.02, "seconds": 12.0}

    monkeypatch.setattr(seedream, "generate_sync", fake_seedream)
    monkeypatch.setattr(image_engine, "seedream_is_main", lambda: state["main"] == "seedream")
    monkeypatch.setattr(image_engine, "record", lambda row: calls["records"].append(row))
    monkeypatch.setattr(image_engine, "_alert_out_of_credit", lambda: calls.__setitem__("alerts", calls["alerts"] + 1))
    monkeypatch.setattr(image_capture, "snapshot", lambda *a, **k: None)
    monkeypatch.setattr(image_twin, "snapshot", lambda *a, **k: None)
    image_engine._state.update(fails=0, paused_until=0.0, pause_reason="", alerted_at=None)

    def gpt(self, *args, **kwargs):
        calls["gpt"].append(kwargs)
        return _GptResp()
    calls["edit"] = ai_models._wrap(gpt, ai_models.adapt_image_edit, "edit")
    calls["generate"] = ai_models._wrap(gpt, ai_models.adapt_image_generate, "generate")
    return calls, state


def _size_of(resp):
    return Image.open(io.BytesIO(base64.b64decode(resp.data[0].b64_json))).size


def test_seedream_makes_the_picture_at_exactly_the_size_gpt_was_asked_for(world):
    calls, _ = world
    resp = calls["generate"](None, model="gpt-image-2", prompt="A bakery post", size="1088x1360", n=1)
    assert calls["gpt"] == [] and len(calls["seedream"]) == 1
    assert _size_of(resp) == (1088, 1360)
    assert calls["records"][-1]["engine"] == "seedream" and calls["records"][-1]["cost"] == round(0.02 * 1.055, 4)


def test_reference_pictures_go_with_an_edit(world):
    calls, _ = world
    photo = io.BytesIO(_png(500, 500))
    photo.name = "p.png"
    calls["edit"](None, model="gpt-image-1", prompt="Put this bottle on a beach", image=[photo], size="1024x1024")
    assert calls["gpt"] == [] and len(calls["seedream"][0]["images"]) == 1


def test_when_seedream_fails_gpt_gets_the_same_request(world):
    calls, state = world
    state["fail"] = seedream.SeedreamError("OpenRouter said 500: busy", status=500)
    calls["generate"](None, model="gpt-image-2", prompt="A bakery post", size="1024x1536")
    assert len(calls["gpt"]) == 1 and calls["gpt"][0]["prompt"] == "A bakery post"
    assert calls["records"][-1] == {**calls["records"][-1], "engine": "gpt", "reason": "error"}


def test_three_failures_in_a_row_skip_seedream_for_a_while(world):
    calls, state = world
    state["fail"] = seedream.SeedreamError("timeout", status=0)
    for _ in range(3):
        calls["generate"](None, model="gpt-image-2", prompt="x", size="1024x1024")
    assert len(calls["seedream"]) == 3
    calls["generate"](None, model="gpt-image-2", prompt="x", size="1024x1024")
    assert len(calls["seedream"]) == 3 and len(calls["gpt"]) == 4      # paused: straight to GPT
    assert image_engine.paused() == "failing"


def test_a_refusal_is_about_that_request_not_seedream_being_down(world):
    calls, state = world
    state["fail"] = seedream.SeedreamError("OpenRouter said 400: Seedream blocked this request (safety)", status=400)
    for _ in range(4):
        calls["generate"](None, model="gpt-image-2", prompt="A model smoking", size="1024x1024")
    assert len(calls["seedream"]) == 4 and image_engine.paused() == ""
    assert calls["records"][-1]["reason"] == "refused"


def test_out_of_credit_pauses_seedream_and_tells_the_team_once(world):
    calls, state = world
    state["fail"] = seedream.SeedreamError("OpenRouter said 402: Insufficient credits", status=402)
    calls["generate"](None, model="gpt-image-2", prompt="x", size="1024x1024")
    calls["generate"](None, model="gpt-image-2", prompt="x", size="1024x1024")
    assert len(calls["seedream"]) == 1 and len(calls["gpt"]) == 2
    assert image_engine.paused() == "out_of_credit" and calls["alerts"] == 1


@pytest.mark.parametrize("extra,reason", [
    ({"mask": b"m"}, "mask"),
    ({"background": "transparent"}, "transparent"),
    ({"n": 2}, "several_pictures"),
])
def test_requests_seedream_cannot_do_go_straight_to_gpt(world, extra, reason):
    calls, _ = world
    calls["edit"](None, model="gpt-image-1", prompt="x", size="1024x1024", **extra)
    assert calls["seedream"] == [] and len(calls["gpt"]) == 1
    assert image_engine.why_gpt({"prompt": "x", **extra}) == reason


def test_more_than_ten_references_go_to_gpt(world):
    calls, _ = world
    calls["edit"](None, model="gpt-image-1", prompt="x", size="1024x1024", image=[_png(10, 10)] * 11)
    assert calls["seedream"] == [] and len(calls["gpt"]) == 1


def test_a_server_without_the_openrouter_key_just_uses_gpt(world):
    calls, state = world
    state["main"] = "gpt"
    calls["generate"](None, model="gpt-image-2", prompt="x", size="1024x1024")
    assert calls["seedream"] == [] and len(calls["gpt"]) == 1 and calls["records"] == []


def test_the_image_test_pages_own_gpt_side_stays_gpt(world):
    calls, _ = world
    token = image_twin.skip.set(True)
    try:
        calls["generate"](None, model="gpt-image-2", prompt="x", size="1024x1024")
    finally:
        image_twin.skip.reset(token)
    assert calls["seedream"] == [] and len(calls["gpt"]) == 1


def test_the_async_client_uses_seedream_too(world, monkeypatch):
    calls, _ = world

    async def gpt(self, *args, **kwargs):
        calls["gpt"].append(kwargs)
        return _GptResp()
    wrapped = ai_models._wrap(gpt, ai_models.adapt_image_generate, "generate")
    resp = asyncio.run(wrapped(None, model="gpt-image-2", prompt="x", size="1024x1536"))
    assert calls["gpt"] == [] and _size_of(resp) == (1024, 1536)


def test_the_format_asked_for_is_kept():
    jpeg = image_engine._fit(_png(), "1024x1024", "jpeg")
    assert jpeg[:3] == b"\xff\xd8\xff" and Image.open(io.BytesIO(jpeg)).size == (1024, 1024)


def test_auto_size_keeps_seedreams_own_size():
    assert Image.open(io.BytesIO(image_engine._fit(_png(), "auto", "png"))).size == (1344, 1680)


def _run_as(filename: str, source: str, names: dict):
    """Run `source` as if it were code in `filename` (the call stack then shows that file)."""
    exec(compile(source, filename, "exec"), names)
    return names


def test_pictures_asked_for_by_the_video_code_go_to_gpt(world):
    calls, _ = world
    names = _run_as("/app/app/agents/social_media_manager/services/video_storyboard_service.py",
                    "def make(edit):\n    return edit(None, model='gpt-image-1', prompt='frame', size='1024x1536')\n",
                    {})
    names["make"](calls["edit"])
    assert calls["seedream"] == [] and len(calls["gpt"]) == 1


def test_video_code_on_a_worker_thread_still_goes_to_gpt(world):
    """The video code makes its pictures in run_in_executor, as in video_creative_service.py."""
    calls, _ = world
    names = _run_as("/app/app/agents/social_media_manager/services/video_creative_service.py",
                    "import asyncio\n"
                    "async def make(gen):\n"
                    "    loop = asyncio.get_running_loop()\n"
                    "    return await loop.run_in_executor(None, lambda: gen(None, model='gpt-image-2', prompt='p', size='1024x1536'))\n",
                    {})
    asyncio.run(names["make"](calls["generate"]))
    assert calls["seedream"] == [] and len(calls["gpt"]) == 1


def test_the_async_video_client_goes_to_gpt(world):
    """video_production_service.py awaits AsyncOpenAI().images.generate directly."""
    calls, _ = world

    async def gpt(self, *args, **kwargs):
        calls["gpt"].append(kwargs)
        return _GptResp()
    wrapped = ai_models._wrap(gpt, ai_models.adapt_image_generate, "generate")
    names = _run_as("/app/app/agents/social_media_manager/services/video_production_service.py",
                    "async def make(gen):\n    return await gen(None, model='gpt-image-2', prompt='p', size='1024x1536')\n",
                    {})
    asyncio.run(names["make"](wrapped))
    assert calls["seedream"] == [] and len(calls["gpt"]) == 1


def test_ordinary_post_pictures_are_not_mistaken_for_video(world):
    calls, _ = world
    names = _run_as("/app/app/agents/social_media_manager/services/image_content_service.py",
                    "def make(gen):\n    return gen(None, model='gpt-image-2', prompt='post', size='1024x1024')\n",
                    {})
    names["make"](calls["generate"])
    assert len(calls["seedream"]) == 1 and calls["gpt"] == []


def test_the_video_files_are_untouched():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1] / "app/agents/social_media_manager/services"
    for name in ("video_creative_service.py", "video_storyboard_service.py", "video_production_service.py"):
        assert "image_engine" not in (root / name).read_text(), name


def test_seedream_is_main_by_itself_wherever_the_key_is(monkeypatch):
    """No switch: having the OpenRouter key is what makes Seedream the main model."""
    monkeypatch.setattr(seedream, "key_now", lambda: "sk-or-test")
    assert image_engine.seedream_is_main() is True and image_engine.status()["main"] == "seedream"
    monkeypatch.setattr(seedream, "key_now", lambda: "")
    assert image_engine.seedream_is_main() is False and image_engine.why_gpt({"prompt": "x"}) == "no_key"


# ── The Brand Playbook's logo corner ─────────────────────────────────────────────────────────────

def _with_text_top_left(w=1344, h=1680):
    """A plain picture with a headline drawn into its top-left corner."""
    from PIL import ImageDraw
    im = Image.new("RGB", (w, h), (200, 30, 90))
    d = ImageDraw.Draw(im)
    for row in range(6):
        for col in range(14):
            d.rectangle([20 + col * 16, 20 + row * 40, 28 + col * 16, 50 + row * 40], fill=(0, 0, 0))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def _logo_prompt(position="top_left", size="large"):
    from app.agents.social_media_manager.services.image_content_service import ImageContentService
    note = ImageContentService.build_logo_space_note({"logo_url": "https://x/logo.png", "logo_position": position,
                                                       "logo_size": size})
    return "Instagram post for a bakery." + note + "\n\n" + ImageContentService.build_logo_final_check(
        {"logo_url": "https://x/logo.png", "logo_position": position, "logo_size": size})


@pytest.mark.parametrize("position,size,expect", [
    ("top_left", "large", ("top_left", 0.16)),
    ("bottom_right", "small", ("bottom_right", 0.08)),
    ("top_center", "medium", ("top_center", 0.12)),  # the app writes 13% here (int(0.14 * 100))
])
def test_the_logo_corner_is_read_from_the_apps_own_instruction(position, size, expect):
    assert image_engine.logo_spot(_logo_prompt(position, size)) == expect


def test_the_default_paths_own_wording_is_read_too():
    prompt = ("\n\n🚨 CRITICAL - KEEP THE BOTTOM-LEFT CORNER PLAIN:\nThe brand's real logo is added to the "
              "bottom-left corner after the image is made (about 14% width × 14% height). For that...")
    assert image_engine.logo_spot(prompt) == ("bottom_left", 0.12)


def test_no_logo_instruction_means_no_check():
    assert image_engine.logo_spot("A bakery post with a headline") is None


def test_a_plain_corner_measures_plain_and_a_headline_does_not():
    spot = ("top_left", 0.16)
    assert image_engine.logo_spot_busyness(_png(), spot) < 1
    assert image_engine.logo_spot_busyness(_with_text_top_left(), spot) > image_engine.LOGO_BUSY


def test_seedream_tries_again_when_it_puts_text_in_the_logo_corner(world, monkeypatch):
    calls, _ = world
    answers = [_with_text_top_left(), _png()]
    monkeypatch.setattr(seedream, "generate_sync", lambda *a, **k: (calls["seedream"].append(1),
                        {"image": answers.pop(0), "cost": 0.02, "seconds": 9})[1])
    calls["generate"](None, model="gpt-image-2", prompt=_logo_prompt(), size="1088x1360")
    assert len(calls["seedream"]) == 2 and calls["gpt"] == []
    row = calls["records"][-1]
    assert row["engine"] == "seedream" and row["tries"] == 2 and row["cost"] == round(2 * 0.02 * 1.055, 4)


def test_gpt_makes_it_when_seedream_fills_the_logo_corner_twice(world, monkeypatch):
    calls, _ = world
    monkeypatch.setattr(seedream, "generate_sync", lambda *a, **k: (calls["seedream"].append(1),
                        {"image": _with_text_top_left(), "cost": 0.02, "seconds": 9})[1])
    calls["generate"](None, model="gpt-image-2", prompt=_logo_prompt(), size="1088x1360")
    assert len(calls["seedream"]) == 2 and len(calls["gpt"]) == 1
    row = calls["records"][-1]
    assert row["engine"] == "gpt" and row["reason"] == "logo_corner" and row["seedream_cost"] > 0
    assert image_engine._state["fails"] == 0  # Seedream answered: not counted towards a pause


def test_the_logo_check_looks_only_at_the_brands_own_corner(world, monkeypatch):
    calls, _ = world  # text top-left, logo bottom-right: nothing to redo
    monkeypatch.setattr(seedream, "generate_sync", lambda *a, **k: (calls["seedream"].append(1),
                        {"image": _with_text_top_left(), "cost": 0.02, "seconds": 9})[1])
    calls["generate"](None, model="gpt-image-2", prompt=_logo_prompt("bottom_right"), size="1088x1360")
    assert len(calls["seedream"]) == 1 and calls["gpt"] == []


def test_on_a_wide_picture_the_check_reaches_as_far_down_as_the_logo():
    """LinkedIn: the logo is 16% of the width, so it reaches about a quarter of the way down. A headline
    starting just below the top 18% (where the first version of this check stopped) is still under it."""
    from PIL import ImageDraw
    im = Image.new("RGB", (1728, 912), (30, 30, 30))
    d = ImageDraw.Draw(im)
    for col in range(12):
        d.rectangle([60 + col * 22, 175, 70 + col * 22, 215], fill=(255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    assert image_engine.logo_spot_busyness(buf.getvalue(), ("top_left", 0.16)) > image_engine.LOGO_BUSY
