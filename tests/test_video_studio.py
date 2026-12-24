"""The Studio tab: what is refused before charging, what each provider request looks like, and what the customer sees."""
import asyncio
import json
from datetime import datetime, timedelta

import pytest
from fastapi import BackgroundTasks, HTTPException
from mongomock_motor import AsyncMongoMockClient

from app.agents.social_media_manager.routers import complete_social_manager as main_router
from app.agents.social_media_manager.routers import video_studio_router as R
from app.agents.social_media_manager.services import video_generation_billing as billing
from app.agents.social_media_manager.services import video_generation_service as vgs
from app.agents.social_media_manager.services import video_pricing as pricing
from app.agents.social_media_manager.services import video_studio_assets as assets
from app.agents.social_media_manager.services import video_studio_service as S
from app.core.config import settings
from app.utils.s3_upload import _public_url

CTX = {"user_id": "u1", "brand_id": "b1"}
PHOTO, VIDEO = _public_url("uploads/p.jpg"), _public_url("uploads/v.mp4")


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture
def db(monkeypatch):
    database = AsyncMongoMockClient()["t"]
    monkeypatch.setattr(vgs, "get_db", lambda: database)
    monkeypatch.setattr(assets, "get_db", lambda: database)
    monkeypatch.setattr(billing, "get_db", lambda: database)
    monkeypatch.setattr(settings, "VIDEO_GENERATION_BILLING_MODE", "off", raising=False)

    async def brand(ctx, db):
        return {"region": "Nigeria", "logo_url": "https://logo/x.png"}
    monkeypatch.setattr(R, "_brand", brand)
    return database


def _make(db, key=None, **fields):
    tasks = BackgroundTasks()
    out = _run(R.make_clip(R.ClipRequest(**{"prompt": "A woman pours juice", **fields}), tasks, db, CTX, key))
    return out, tasks


def _scene(tasks):
    return tasks.tasks[0].args[1]["scenes"][0]


def _refused(db, **fields):
    with pytest.raises(HTTPException) as e:
        _make(db, **fields)
    assert e.value.status_code == 400
    return e.value.detail


# ── Making a clip ───────────────────────────────────────────────────────────

def test_a_text_clip_sends_the_chosen_shape_quality_length_and_sound(db):
    out, tasks = _make(db, seconds=8, shape="1:1", quality="480p", sound="off")
    args, seconds = S.build_arguments(_scene(tasks), S.WAN_TEXT)
    assert (args["aspect_ratio"], args["resolution"], args["duration"], args["audio"]) == ("1:1", "480p", 8, False)
    assert seconds == 8 and tasks.tasks[0].args[3] == "studio_text"
    assert out["responseData"]["status"] == "making"


def test_a_photo_clip_animates_that_photo_and_can_keep_its_shape(db):
    _, tasks = _make(db, mode="image", image_url=PHOTO, shape="match", prompt="")
    args, _ = S.build_arguments(_scene(tasks), S.WAN_IMAGE)
    assert args["start_image_url"] == PHOTO and args["aspect_ratio"] == "adaptive"


def test_a_saved_character_turns_a_text_clip_into_a_reference_clip(db):
    saved = _run(assets.save("u1", "b1", "character", "Amina", "student", PHOTO))
    _, tasks = _make(db, asset_ids=[saved["id"]])
    args, _ = S.build_arguments(_scene(tasks), S.WAN_REFERENCE)
    assert tasks.tasks[0].args[3] == "studio_reference"
    assert args["reference_image_urls"] == [PHOTO] and "Image 1 is the person (Amina)" in args["prompt"]


def test_another_brands_character_is_refused(db):
    saved = _run(assets.save("u2", "b2", "character", "Amina", "student", PHOTO))
    assert "not available" in _refused(db, asset_ids=[saved["id"]])


def test_speech_that_cannot_fit_is_refused_with_the_number_that_does(db):
    assert "about 10 fit in 5 seconds" in _refused(db, seconds=5, spoken_line="word " * 30)


def test_the_spoken_line_reaches_the_model_word_for_word(db):
    _, tasks = _make(db, seconds=10, spoken_line="Order today for five thousand naira.", on_camera=True)
    prompt = _scene(tasks)["video_prompt"]
    assert '"Order today for five thousand naira."' in prompt and "person on camera" in prompt


@pytest.mark.parametrize("fields", [
    {"mode": "image", "image_url": "http://169.254.169.254/latest"},
    {"mode": "reference", "references": [{"url": "https://evil.example/x.jpg"}]},
    {"mode": "edit", "video_url": "https://evil.example/x.mp4"},
    {"mode": "extend", "video_url": "file:///etc/passwd"},
])
def test_media_outside_our_storage_is_refused(db, fields):
    assert "upload" in _refused(db, **fields)


def test_nothing_to_go_on_is_refused(db):
    assert "describe" in _refused(db, prompt="  ")
    assert "at least one photo" in _refused(db, mode="reference")


# ── Edit and extend ─────────────────────────────────────────────────────────

def _length(monkeypatch, seconds):
    monkeypatch.setattr(S, "probe", lambda _: {"seconds": seconds, "width": 720, "height": 1280})


def test_an_edit_is_priced_by_the_measured_length_not_the_claimed_one(db, monkeypatch):
    _length(monkeypatch, 11.2)
    _, tasks = _make(db, mode="edit", video_url=VIDEO, seconds=3)
    assert _scene(tasks)["duration_seconds"] == 12


def test_a_video_too_long_to_edit_is_refused(db, monkeypatch):
    _length(monkeypatch, 42)
    assert "42 seconds" in _refused(db, mode="edit", video_url=VIDEO)


def test_an_extension_sends_the_new_seconds_only(db):
    _, tasks = _make(db, mode="extend", video_url=VIDEO, seconds=10)
    args, _ = S.build_arguments(_scene(tasks), S.OMNI_EXTEND)
    assert args["duration"] == 10 and args["video_url"] == VIDEO
    assert "up to 10 seconds" in _refused(db, mode="extend", video_url=VIDEO, seconds=12)


@pytest.mark.parametrize("result,source,added,only_new", [(8.1, 5, 8, True), (13.0, 5, 8, False), (10.0, 10, 10, True),
                                                          (20.1, 10, 10, False)])
def test_telling_a_new_part_from_the_whole_video(result, source, added, only_new):
    assert S.is_only_the_new_part(result, source, added) is only_new


def test_an_extension_that_cannot_be_joined_is_still_delivered(monkeypatch):
    def broken(_):
        raise S.StudioError("no")
    monkeypatch.setattr(S, "probe", broken)
    assert _run(S.whole_video("/x.mp4", VIDEO, 8)) is None


def test_the_engine_renders_a_studio_scene_and_keeps_what_it_extends(monkeypatch):
    seen = {}

    async def fake_submit(model, arguments, timeout, scene_num, job_id=None):
        seen["model"], seen["arguments"] = model, arguments
        return {"video": {"url": "https://fal/x.mp4"}}

    async def fake_store(result, model, seconds, extends=None):
        seen["extends"] = extends
        return "https://ours/x.mp4", 0.5

    monkeypatch.setattr(vgs.VideoGenerationService, "_submit_and_poll", staticmethod(fake_submit))
    monkeypatch.setattr(vgs.VideoGenerationService, "_store_clip", staticmethod(fake_store))
    scene = S.scene("extend", "carry on", 6, video_url=VIDEO)
    url, _ = _run(vgs.VideoGenerationService._generate_scene_fal(scene, S.OMNI_EXTEND, job_id=None))
    assert url == "https://ours/x.mp4" and seen["model"] == S.OMNI_EXTEND and seen["extends"] == VIDEO


# ── Credits ─────────────────────────────────────────────────────────────────

def test_prices_follow_the_existing_table():
    for mode in ("text", "image", "reference"):
        assert pricing.video_type_for(S.OUTCOMES[mode]) == "complex_cinematic"
    for mode in ("edit", "extend"):
        assert pricing.video_type_for(S.OUTCOMES[mode]) == "high_quality"


def test_not_enough_credits_is_a_402_and_makes_nothing(db, monkeypatch):
    async def decline(*a, **kw):
        raise billing.BillingDeclined("Top up to continue.", {"credits_required": 2, "credits_remaining": 0})
    monkeypatch.setattr(billing, "start", decline)
    out, tasks = _make(db)
    assert out.status_code == 402 and json.loads(out.body)["responseData"]["credits_required"] == 2
    assert not tasks.tasks and _run(db["video_generation_jobs"].count_documents({})) == 0


def test_a_double_click_makes_one_clip(db, monkeypatch):
    async def start(user_id, storyboard, outcome, voice="", key=None, **kw):
        existing = await db["video_generation_jobs"].find_one({"job_id": "J"}) is not None
        return {"job_id": "J", "billing": None, "existing": existing}
    monkeypatch.setattr(billing, "start", start)
    _make(db, key="k")
    out, tasks = _make(db, key="k")
    assert out["responseData"]["job_id"] == "J" and not tasks.tasks
    assert _run(db["video_generation_jobs"].count_documents({})) == 1


@pytest.mark.parametrize("request_", [
    {"outcome": "studio_edit", "storyboard": {"scenes": [{"duration_seconds": 1}]}},
    {"outcome": "quick_video", "storyboard": {"scenes": [{"duration_seconds": 1, "studio": {"mode": "text"}}]}},
])
def test_the_storyboard_endpoint_cannot_be_used_to_buy_a_studio_clip_cheaply(request_):
    with pytest.raises(HTTPException) as e:
        _run(main_router.generate_video_from_storyboard(
            main_router.VideoFromStoryboardRequest(**request_), BackgroundTasks(), {"claims": {"userId": "u1"}}, None))
    assert e.value.status_code == 400


# ── What the customer sees ──────────────────────────────────────────────────

def test_a_failed_clip_names_no_provider():
    job = {"job_id": "J", "status": "complete", "studio": {},
           "clips": [{"video_url": None, "routed_model": S.WAN_TEXT, "error": f"{S.WAN_TEXT}: boom", "cost_usd": 1}]}
    seen = S.public_job(job)
    assert seen["status"] == "failed" and "returned" in seen["error"]
    assert "wan" not in json.dumps(seen).lower() and "cost" not in json.dumps(seen)


def test_a_slow_clip_is_still_being_made():
    seen = S.public_job({"status": "generating", "clips": [{"pending": True, "video_url": None}]})
    assert seen["status"] == "making" and seen["slow"]


def test_only_the_brands_own_clips_are_listed_opened_or_joined(db):
    _run(db["video_generation_jobs"].insert_many([
        {"job_id": "mine", "brand_id": "b1", "studio": {"title": "A"}, "created_at": datetime.utcnow(),
         "status": "complete", "clips": [{"video_url": VIDEO}]},
        {"job_id": "theirs", "brand_id": "b2", "studio": {}, "status": "complete", "clips": [{"video_url": VIDEO}]},
        {"job_id": "storyboard", "brand_id": "b1", "status": "complete", "clips": [{"video_url": VIDEO}]},
    ]))
    assert [c["job_id"] for c in _run(R.recent_clips(CTX))["responseData"]["clips"]] == ["mine"]
    with pytest.raises(HTTPException) as e:
        _run(R.one_clip("theirs", CTX))
    assert e.value.status_code == 404
    with pytest.raises(HTTPException):
        _run(R.finish(R.FinishRequest(job_ids=["mine", "theirs"]), db, CTX))
    done = _run(R.finish(R.FinishRequest(job_ids=["mine"]), db, CTX))
    assert done["responseData"]["video_url"] == VIDEO


def test_joining_keeps_the_order_asked_for(db, monkeypatch):
    from app.agents.social_media_manager.services.video_merge_service import VideoMergeService
    _run(db["video_generation_jobs"].insert_many([
        {"job_id": n, "brand_id": "b1", "studio": {}, "status": "complete", "clips": [{"video_url": f"u{n}"}]}
        for n in ("1", "2", "3")]))
    seen = {}

    async def merge(urls, overlay_texts=None, logo=None, keep_shape=False):
        seen.update(urls=urls, logo=logo, keep_shape=keep_shape)
        return "joined"
    monkeypatch.setattr(VideoMergeService, "merge_clips", staticmethod(merge))
    _run(R.finish(R.FinishRequest(job_ids=["3", "1", "2"], use_logo=True), db, CTX))
    assert seen["urls"] == ["u3", "u1", "u2"] and seen["logo"]["url"] == "https://logo/x.png" and seen["keep_shape"]


# ── Characters, locations and adverts ───────────────────────────────────────

def _add(db, **fields):
    tasks = BackgroundTasks()
    return _run(R.add_asset(R.AssetRequest(**fields), tasks, db, CTX, None)), tasks


def test_uploading_a_character_is_ready_at_once_and_not_charged(db, monkeypatch):
    async def charge(*a):
        raise AssertionError("an upload must not be charged")
    monkeypatch.setattr(assets, "charge", charge)
    out, tasks = _add(db, kind="character", name="Amina", image_url=PHOTO)
    assert out["responseData"]["status"] == "ready" and not tasks.tasks


@pytest.mark.parametrize("works", [True, False])
def test_a_drawing_is_settled_whether_or_not_it_works(db, monkeypatch, works):
    import base64
    from types import SimpleNamespace as N
    from app.services.AIService import client
    from app.utils import s3_upload
    settled = {}

    def generate(**kw):
        if not works:
            raise RuntimeError("no")
        return N(data=[N(b64_json=base64.b64encode(b"x").decode())])

    async def upload(*a, **kw):
        return PHOTO

    async def settle(job_id, job=None, **kw):
        settled[job_id] = len(job["clips"])
    monkeypatch.setattr(client.images, "generate", generate)
    monkeypatch.setattr(s3_upload, "upload_bytes", upload)
    monkeypatch.setattr(billing, "settle", settle)
    out, tasks = _add(db, kind="location", name="Shop", description="a bright shop in Yaba")
    asset_id = out["responseData"]["id"]
    assert out["responseData"]["status"] == "drawing"
    _run(assets.draw(*tasks.tasks[0].args))
    assert _run(assets.find("b1", asset_id))["status"] == ("ready" if works else "failed")
    assert settled == {asset_id: 1 if works else 0}


def test_a_drawing_whose_server_went_away_shows_as_failed(db):
    old = {"id": "a", "kind": "character", "name": "A", "status": "drawing",
           "created_at": datetime.utcnow() - timedelta(minutes=11)}
    assert assets._public(old)["status"] == "failed"


def test_a_character_can_only_be_deleted_by_its_own_brand(db):
    saved = _run(assets.save("u1", "b1", "character", "Amina", "", PHOTO))
    assert not _run(assets.delete("b2", saved["id"])) and _run(assets.delete("b1", saved["id"]))


def test_an_advert_script_that_runs_long_gets_a_longer_clip(monkeypatch):
    from types import SimpleNamespace as N
    from app.services.AIService import AIService
    plan = S.AdPlan(title="Juice", scene="A woman pours juice.", spoken_line="word " * 28, on_camera=True)

    async def complete(request, response_model=None):
        return N(choices=[N(message=N(parsed=plan))])
    monkeypatch.setattr(AIService, "structured_chat_completion", staticmethod(complete))
    out = _run(S.plan_advert("sell juice", "product", "vlog", 10, {}))
    S.check_speech(out["spoken_line"], out["seconds"])
    assert out["seconds"] == 13


def test_the_advert_writer_is_told_not_to_invent_or_pose_as_a_customer():
    system = S.plan_messages("sell juice", "product", "testimonial", 10, {})[0]["content"]
    assert "Never invent prices" in system and "never claim to be a real customer" in system


@pytest.mark.parametrize("head,kind", [(b"\x89PNG\r\n\x1a\n" + b"0" * 8, "image"), (b"\0\0\0\x18ftypmp42" + b"0" * 4, "video"),
                                       (b"\0\0\0\x18ftypheic" + b"0" * 4, None), (b"<html><script>1", None)])
def test_uploads_are_judged_by_their_contents(head, kind):
    assert R._kind_of(head) == kind


@pytest.mark.parametrize("size,canvas", [("720,1280", (1080, 1920)), ("1280,720", (1920, 1080)), ("960,960", (1080, 1080)),
                                         ("", (1080, 1920))])
def test_a_joined_video_takes_the_first_clips_shape(monkeypatch, size, canvas):
    from types import SimpleNamespace as N
    from app.agents.social_media_manager.services import video_merge_service as M
    monkeypatch.setattr(M.subprocess, "run", lambda *a, **kw: N(stdout=size, stderr=b""))
    assert M.VideoMergeService._frame_size("x.mp4") == canvas
