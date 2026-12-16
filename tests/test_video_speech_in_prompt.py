"""
EXPERIMENT: Complex / Cinematic (Wan 3.0), Advanced References (Seedance 2.0) and High Quality (Gemini Omni Flash) are given a scene's spoken line in
the clip prompt, so they can be tried on a script with dialogue. Only the talking avatar reads `dialogue` otherwise.
The customer sees a normal finished clip (no warning); the scene is only logged.
"""
import asyncio
import sys
import types

import pytest

from app.agents.social_media_manager.services import video_generation_service as V
from app.core.config import settings


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


LINE = 'I used to spend hours "posting" every week'


def test_the_spoken_line_is_added_in_quotes_with_lip_sync_and_single_speaker_instructions():
    out = V.with_spoken_line("A woman at her desk, slow push-in", LINE)
    assert out.startswith("A woman at her desk, slow push-in")
    assert "saying exactly: \"I used to spend hours 'posting' every week\"" in out    # inner quotes can't break it
    assert "lips moving in sync" in out and "Only this person speaks" in out


def test_no_line_means_no_change():
    assert V.with_spoken_line("A woman at her desk", "  ") == "A woman at her desk"
    assert V.with_spoken_line("A woman at her desk", None) == "A woman at her desk"


class _Stop(Exception):
    pass


@pytest.fixture
def sent(monkeypatch):
    calls = []

    async def fake_submit(model, arguments, timeout, scene_num, job_id=None):
        calls.append((model, arguments))
        raise _Stop()

    monkeypatch.setitem(sys.modules, "fal_client", types.ModuleType("fal_client"))
    monkeypatch.setattr(V.VideoGenerationService, "_submit_and_poll", staticmethod(fake_submit))
    monkeypatch.setattr(settings, "FAL_API_KEY", "k", raising=False)
    return calls


def _clip(model, dialogue, notes):
    scene = {"scene_number": 1, "frame_image_url": "https://img/f.png", "duration_seconds": 5,
             "video_prompt": "A woman at her desk", "dialogue": dialogue}
    with pytest.raises(_Stop):
        _run(V.VideoGenerationService._generate_scene_fal(scene, model, V.DEFAULT_AVATAR_VOICE, "job1", notes=notes))


@pytest.mark.parametrize("model", [V._WAN_3, V._SEEDANCE_FAST, V._OMNI_FLASH])
def test_the_speech_models_get_the_line_but_the_clip_carries_no_warning(sent, model, capsys):
    notes = {}
    _clip(model, "Jane has got this", notes)
    prompt = sent[-1][1]["prompt"]
    assert 'saying exactly: "Jane has got this"' in prompt
    assert prompt.startswith("A woman at her desk") and "same face" in prompt      # face guidance is still there
    assert notes == {}                                                              # nothing for the customer to see
    assert "SPEECH-IN-PROMPT experiment" in capsys.readouterr().out                 # ...but the log records it


@pytest.mark.parametrize("model", [V._WAN_3, V._SEEDANCE_FAST, V._OMNI_FLASH])
def test_a_scene_with_no_dialogue_is_sent_without_speech(sent, model, capsys):
    notes = {}
    _clip(model, None, notes)
    assert "saying exactly" not in sent[-1][1]["prompt"] and notes == {}
    assert "SPEECH-IN-PROMPT" not in capsys.readouterr().out


@pytest.mark.parametrize("model", [V._H3_MAX, V._KLING_STANDARD, V._PIXVERSE])
def test_other_models_are_left_alone(sent, model):
    notes = {}
    _clip(model, "Jane has got this", notes)
    assert "saying exactly" not in sent[-1][1]["prompt"] and notes == {}


def test_a_finished_clip_on_the_experiment_models_has_no_warning(monkeypatch):
    clips = []

    class Col:
        async def update_one(self, flt, update):
            if "$push" in update:
                clips.append(update["$push"]["clips"])

    async def fake_scene(scene, model, voice, job_id, notes=None):
        return "https://cdn/clip.mp4", 0.5

    monkeypatch.setattr(V, "_jobs_collection", lambda: Col())
    monkeypatch.setattr(V.VideoGenerationService, "_generate_scene_fal", staticmethod(fake_scene))
    story = {"scenes": [{"scene_number": 1, "duration_seconds": 5, "video_prompt": "x", "dialogue": "Hi",
                         "frame_image_url": "u"}]}
    _run(V.VideoGenerationService.run_job("J1", story, [], "advanced_references"))
    assert clips[0]["warning"] is None and clips[0]["routed_model"] == V._SEEDANCE_FAST
    assert clips[0]["fallback_used"] is False


def test_seedance_is_given_longer_than_the_default_to_finish():
    assert V._MODEL_TIMEOUT_OVERRIDES[V._SEEDANCE_FAST] == 900 > V._FAL_SUBSCRIBE_TIMEOUT_SECONDS


# ── a refused clip is retried unchanged before its sound is ever dropped ─────

AUDIO = "content_policy_violation: the generated audio was flagged as sensitive content"
IMAGE = ("content_policy_violation: image_url: The images or videos provided may contain likenesses of real people "
         "or other private information that cannot be processed.")


@pytest.fixture
def refusals(monkeypatch):
    """_submit_and_poll answers in order from `plan`: a refusal message, or None for success. Returns the generate_audio
    value of each request actually sent."""
    calls = []

    def configure(plan):
        plan = list(plan)

        async def fake_submit(model, arguments, timeout, scene_num, job_id=None):
            calls.append(arguments.get("generate_audio"))
            refusal = plan.pop(0)
            if refusal:
                raise RuntimeError(refusal)
            return {"video": {"url": "https://fal/clip.mp4"}}

        async def fake_store(result, model, seconds):
            return "https://cdn/clip.mp4", 0.1

        monkeypatch.setitem(sys.modules, "fal_client", types.ModuleType("fal_client"))
        monkeypatch.setattr(V.VideoGenerationService, "_submit_and_poll", staticmethod(fake_submit))
        monkeypatch.setattr(V.VideoGenerationService, "_store_clip", staticmethod(fake_store))
        monkeypatch.setattr(settings, "FAL_API_KEY", "k", raising=False)
        return calls
    return configure


def _scene_clip(model, dialogue):
    scene = {"scene_number": 1, "frame_image_url": "https://img/f.png", "duration_seconds": 5,
             "video_prompt": "A woman at her desk", "dialogue": dialogue}
    return _run(V.VideoGenerationService._generate_scene_fal(scene, model, V.DEFAULT_AVATAR_VOICE, "job1"))


def test_a_refused_start_image_is_retried_with_the_sound_on_not_made_silent(refusals):
    """The staging case: 'likenesses of real people' on image_url, then it passed on the retry."""
    calls = refusals([IMAGE, None])
    assert _scene_clip(V._SEEDANCE_FAST, "Jane has got this")[0] == "https://cdn/clip.mp4"
    assert calls == [True, True]


def test_a_refused_start_image_is_retried_even_when_nobody_speaks_in_the_scene(refusals):
    calls = refusals([IMAGE, None])
    _scene_clip(V._SEEDANCE_FAST, None)
    assert calls == [True, True]                      # the audio is not the problem, so it is not touched


def test_a_start_image_refused_three_times_finally_goes_ahead_without_sound(refusals):
    calls = refusals([IMAGE, IMAGE, IMAGE, None])
    _scene_clip(V._SEEDANCE_FAST, "Jane has got this")
    assert calls == [True, True, True, False]         # initial + 2 unchanged retries, then sound off as a last resort


def test_a_flagged_audio_track_on_a_spoken_scene_gets_one_unchanged_retry_first(refusals):
    calls = refusals([AUDIO, None])
    _scene_clip(V._SEEDANCE_FAST, "Jane has got this")
    assert calls == [True, True]


def test_a_flagged_audio_track_on_a_scene_nobody_speaks_in_drops_the_sound_straight_away(refusals):
    calls = refusals([AUDIO, None])
    _scene_clip(V._SEEDANCE_FAST, None)
    assert calls == [True, False]                     # unchanged behaviour


def test_a_retry_that_fails_for_another_reason_is_not_swallowed(refusals):
    refusals([IMAGE, "503 service unavailable"])
    with pytest.raises(RuntimeError):
        _scene_clip(V._SEEDANCE_FAST, "Jane has got this")


def test_a_refused_start_image_counts_as_worth_retrying_on_any_model():
    assert V.is_retryable(RuntimeError(IMAGE))
    assert not V.is_retryable(RuntimeError("content_policy_violation: prompt refused"))


# ── speech that flows: sized clips, an off-screen voiceover, a line carried on from the one before ─────────────────

def test_a_scene_with_nobody_in_it_gets_an_off_screen_voiceover_not_a_person_on_camera():
    out = V.with_spoken_line("A plain handbag on a simple table, slow push-in", "Your product might not be the problem.",
                             on_camera=False)
    assert 'saying exactly: "Your product might not be the problem."' in out
    assert "off-screen narrator" in out and "no speaker is shown" in out
    assert "person on camera" not in out and "lips" not in out


def test_the_speech_starts_at_once_and_runs_at_an_even_pace():
    assert "no pause before the first word" in V.with_spoken_line("A woman at her desk", "Hello")


def test_a_line_after_another_is_said_as_its_continuation():
    out = V.with_spoken_line("x", "Sometimes, the way you're presenting it is.", on_camera=False,
                             previous_line="Your product might not be the problem.")
    assert '("Your product might not be the problem.", already said; do not say it again)' in out
    assert "continuation" in out
    assert "continuation" not in V.with_spoken_line("x", "Hello", previous_line="  ")


@pytest.mark.parametrize("line, scene_seconds, expected", [
    ("Your product might not be the problem.", 5, 5),      # 7 words: 3.5s (2 words a second) + 1s room
    ("Hi", 5, 3),                                           # never under the model's 3s minimum
    ("one two three four five six seven eight nine ten eleven twelve thirteen", 5, 5),  # never over the scene
    ("one two three four five six seven eight nine ten eleven twelve thirteen", 10, 8),
])
def test_a_spoken_clip_is_as_long_as_its_line_needs_and_never_longer_than_the_scene(line, scene_seconds, expected):
    assert V.spoken_clip_seconds(line, scene_seconds, shortest=3) == expected


@pytest.mark.parametrize("model", [V._WAN_3, V._OMNI_FLASH])
def test_the_two_speech_models_get_a_clip_sized_to_the_line(sent, model):
    _clip(model, "Try it today, my friends.", {})       # 5 words: 2.5s at 2 words a second + 1s room
    assert sent[-1][1]["duration"] == 4


@pytest.mark.parametrize("model", [V._WAN_3, V._OMNI_FLASH])
def test_a_scene_nobody_speaks_in_keeps_its_full_length(sent, model):
    _clip(model, None, {})
    assert sent[-1][1]["duration"] == 5


def test_a_product_only_scene_is_sent_as_a_voiceover(sent):
    scene = {"scene_number": 1, "frame_image_url": "https://img/f.png", "duration_seconds": 5,
             "video_prompt": "A plain handbag on a simple table", "dialogue": "Your product might not be the problem."}
    with pytest.raises(_Stop):
        _run(V.VideoGenerationService._generate_scene_fal(scene, V._WAN_3, V.DEFAULT_AVATAR_VOICE, "job1"))
    prompt = sent[-1][1]["prompt"]
    assert "off-screen narrator" in prompt and "person on camera" not in prompt


def test_each_scene_is_given_the_line_spoken_before_it(monkeypatch):
    seen = []

    class Col:
        async def update_one(self, flt, update):
            pass

    async def fake_scene(scene, model, voice, job_id, notes=None):
        seen.append(scene.get("previous_line"))
        return "https://cdn/clip.mp4", 0.5

    monkeypatch.setattr(V, "_jobs_collection", lambda: Col())
    monkeypatch.setattr(V.VideoGenerationService, "_generate_scene_fal", staticmethod(fake_scene))
    story = {"scenes": [
        {"scene_number": 1, "duration_seconds": 5, "video_prompt": "x", "dialogue": "First line.", "frame_image_url": "u"},
        {"scene_number": 2, "duration_seconds": 5, "video_prompt": "x", "dialogue": "Second line.", "frame_image_url": "u"},
        {"scene_number": 3, "duration_seconds": 5, "video_prompt": "x", "dialogue": None, "frame_image_url": "u"},
        {"scene_number": 4, "duration_seconds": 5, "video_prompt": "x", "dialogue": "Last.", "frame_image_url": "u"},
    ]}
    _run(V.VideoGenerationService.run_job("J1", story, [], "complex_cinematic"))
    assert seen == ["", "First line.", "Second line.", ""]
    assert "previous_line" not in story["scenes"][0]           # the stored storyboard is not changed


def test_the_speech_is_asked_to_be_calm_and_unhurried_not_just_steady():
    out = V.with_spoken_line("x", "Hello there")
    assert "a little slower than everyday conversation" in out and "never rushed" in out
    assert "no pause before the first word" in out        # the earlier dead-air fix stays


def test_a_spoken_clip_allows_two_words_a_second_not_two_and_a_half():
    ten_words = "one two three four five six seven eight nine ten"
    assert V.spoken_clip_seconds(ten_words, 10, shortest=3) == 6      # 5s of speech + 1s room (was 5)
