"""The model tiers and the adapter that keeps every OpenAI call valid after the 2026-27 retirements."""
import asyncio
import subprocess

import pytest

from app.core import ai_models


def test_retired_names_map_to_current_tiers():
    assert ai_models.current("gpt-4o-mini") == ai_models.SMALL
    assert ai_models.current("gpt-4o") == ai_models.WRITER
    assert ai_models.current("gpt-4.1") == ai_models.WRITER
    assert ai_models.current("gpt-5") == ai_models.DEEP
    # Models that are not retiring are left alone.
    for name in ("gpt-5.4", "gpt-5.5", "gpt-5.6-luna", "gpt-image-2", "whisper-1", "text-embedding-3-small"):
        assert ai_models.current(name) == name


def test_defaults_are_openais_named_replacements():
    assert ai_models.SMALL == "gpt-6-luna"
    assert ai_models.WRITER == "gpt-6-luna"
    assert ai_models.DEEP == "gpt-6.2-sol"


def test_old_style_call_is_rewritten_for_luna():
    out = ai_models.adapt_chat({"model": "gpt-4o-mini", "temperature": 0.4, "max_tokens": 300,
                                "presence_penalty": 0.2, "frequency_penalty": 0.1, "stop": ["\n"], "top_p": 0.9,
                                "messages": []})
    assert out == {"model": "gpt-6-luna", "reasoning_effort": "none", "max_completion_tokens": 556, "messages": []}


def test_sol_gets_low_effort_and_reasoning_headroom():
    out = ai_models.adapt_chat({"model": "gpt-5", "max_tokens": 100, "messages": []})
    assert out["model"] == "gpt-6.2-sol"
    assert out["reasoning_effort"] == "low"
    assert out["max_completion_tokens"] == 1700


def test_explicit_settings_are_kept():
    out = ai_models.adapt_chat({"model": "gpt-6-luna", "reasoning_effort": "low", "max_completion_tokens": 900,
                                "temperature": 1, "messages": []})
    assert out == {"model": "gpt-6-luna", "reasoning_effort": "low", "max_completion_tokens": 900,
                   "temperature": 1, "messages": []}


def test_empty_max_tokens_is_dropped_not_sent():
    out = ai_models.adapt_chat({"model": "gpt-4o-mini", "max_tokens": None, "temperature": 0, "messages": []})
    assert "max_tokens" not in out and "max_completion_tokens" not in out and "temperature" not in out


def test_adapting_twice_changes_nothing():
    once = ai_models.adapt_chat({"model": "gpt-4o", "temperature": 0.7, "max_tokens": 50, "messages": []})
    assert ai_models.adapt_chat(dict(once)) == once


def test_other_models_untouched():
    args = {"model": "gpt-5.4", "temperature": 0.3, "max_completion_tokens": 400, "messages": []}
    assert ai_models.adapt_chat(dict(args)) == args


def test_responses_api_drops_temperature_for_gpt6():
    out = ai_models.adapt_responses({"model": "gpt-4o", "temperature": 0.2, "input": "x"})
    assert out == {"model": "gpt-6-luna", "input": "x"}


def test_install_rewrites_real_sdk_calls():
    """After install(), the SDK's own create() receives the adapted arguments (sync and async)."""
    import openai
    
    ai_models.install()
    ai_models.install()  # idempotent
    seen = []

    def fake_post(path, *, body=None, **kw):
        seen.append(body)
        raise RuntimeError("stop")

    async def fake_apost(path, *, body=None, **kw):
        seen.append(body)
        raise RuntimeError("stop")

    sync = openai.OpenAI(api_key="x")
    sync.chat.completions._post = fake_post
    with pytest.raises(RuntimeError):
        sync.chat.completions.create(model="gpt-4o-mini", temperature=0.5, max_tokens=10,
                                     messages=[{"role": "user", "content": "hi"}])
    client = openai.AsyncOpenAI(api_key="x")
    client.chat.completions._post = fake_apost
    with pytest.raises(RuntimeError):
        asyncio.run(client.chat.completions.create(model="gpt-4o", temperature=0.5,
                                                   messages=[{"role": "user", "content": "hi"}]))
    assert seen[0]["model"] == "gpt-6-luna" and "temperature" not in seen[0]
    assert seen[0]["max_completion_tokens"] == 266 and "max_tokens" not in seen[0]
    assert seen[1]["model"] == "gpt-6-luna" and seen[1]["reasoning_effort"] == "none"


def test_no_retired_model_names_left_in_code():
    """Retired names may appear only in the replacement table, price tables and comments."""
    out = subprocess.run(["git", "grep", "-nE", r"[\"'](gpt-4o|gpt-4o-mini|gpt-4\.1|gpt-5)[\"']", "--", "app/*.py"],
                         capture_output=True, text=True).stdout
    allowed = ("app/core/ai_models.py", "app/core/ai_usage.py", "app/agents/inbox/onebox.py",
               "app/agents/inbox/evals/runner.py", "app/agents/inbox/llm.py",
               "content_generation_service.py", "app/model_watch/")
    left = [line for line in out.splitlines() if not any(a in line.split(':', 1)[0] for a in allowed)]
    assert left == []


def test_every_model_setting_used_in_code_exists():
    """A name missing here only fails when that feature runs (product photo reading used
    RICH_EFFORT before this file had it), so check them all up front."""
    import pathlib
    import re
    import app
    from app.core import ai_models

    root = pathlib.Path(app.__file__).parent if app.__file__ else pathlib.Path(next(iter(app.__path__)))
    used = {name for f in root.rglob("*.py")
            for name in re.findall(r"\bai_models\.([A-Za-z_]\w*)", f.read_text(encoding="utf-8")) if name != "py"}
    assert used, "no uses found: is the search looking in the right folder?"
    assert sorted(n for n in used if not hasattr(ai_models, n)) == []


def test_no_gpt5x_model_names_left_in_code():
    """gpt-5.4 / 5.4-mini / 5.5 / 5.6-luna were replaced by the GPT-6 tiers after the 2026-12-05
    staging side-by-side test. Only price tables and the eval judge (kept for comparable scores) name them."""
    out = subprocess.run(["git", "grep", "-nE", r"[\"']gpt-5\.[0-9][a-z0-9.-]*[\"']", "--", "app/*.py"],
                         capture_output=True, text=True).stdout
    allowed = ("app/core/ai_models.py", "app/core/ai_usage.py", "app/agents/inbox/onebox.py",
               "app/agents/inbox/evals/runner.py", "app/model_watch/")
    left = [line for line in out.splitlines() if not any(a in line.split(':', 1)[0] for a in allowed)]
    assert left == []


def test_chat_completion_passes_reasoning_effort():
    from app.domain.models.chat_model import ChatMessage, ChatModel
    from app.services import AIService as svc

    seen = {}

    class Fake:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    seen.update(kw)
                    return "ok"

    real = svc.client
    svc.client = Fake
    try:
        req = ChatModel(model=ai_models.DEEP, messages=[ChatMessage(content="hi")], temperature=1,
                        reasoning_effort=ai_models.RICH_EFFORT)
        assert asyncio.run(svc.AIService.chat_completion(req)) == "ok"
    finally:
        svc.client = real
    assert seen["reasoning_effort"] == "medium" and seen["model"] == "gpt-6.2-sol"


def test_inbox_calls_use_the_configured_reasoning_effort():
    import asyncio as _a
    from app.agents.inbox import agent, llm
    from app.core.config import settings

    seen = {}

    async def fake(model, system, user, **kw):
        seen.update(kw)
        return {}

    real = llm.chat_json
    llm.chat_json = fake
    try:
        _a.run(agent.model_llm("gpt-6-luna")("s", "u"))
    finally:
        llm.chat_json = real
    assert settings.INBOX_REASONING_EFFORT == "medium" and seen["reasoning_effort"] == "medium"


def test_image_tiers_default_to_gpt_image_2_6():
    assert ai_models.IMAGE_EDIT == "gpt-image-2.6-sunburst"
    assert ai_models.IMAGE_GENERATE == "gpt-image-2.6-flare"


def test_retired_image_models_go_to_edit_or_generate_by_endpoint():
    for old in ("gpt-image-2", "gpt-image-2-2026-04-21", "gpt-image-1", "gpt-image-1.5"):
        assert ai_models.current_image(old, edit=True) == ai_models.IMAGE_EDIT
        assert ai_models.current_image(old, edit=False) == ai_models.IMAGE_GENERATE
    # DALL-E callers read a URL the new models don't return, so they're left alone.
    assert ai_models.current_image("dall-e-2", edit=True) == "dall-e-2"
    assert ai_models.current_image("gpt-image-2.6-flare", edit=True) == "gpt-image-2.6-flare"
    assert ai_models.runtime_targets("gpt-image-2") == ["gpt-image-2.6-flare", "gpt-image-2.6-sunburst"]
    assert ai_models.runtime_targets("gpt-4o-mini") == [ai_models.SMALL]


def test_install_reroutes_real_image_calls():
    """images.edit and images.generate (sync and async) reach the SDK with the new model names."""
    import io
    import openai

    ai_models.install()
    seen = []

    def fake_post(path, *, body=None, **kw):
        seen.append((path, body["model"]))
        raise RuntimeError("stop")

    async def fake_apost(path, *, body=None, **kw):
        seen.append((path, body["model"]))
        raise RuntimeError("stop")

    sync = openai.OpenAI(api_key="x")
    sync.images._post = fake_post
    with pytest.raises(RuntimeError):
        sync.images.generate(model="gpt-image-2", prompt="p")
    with pytest.raises(RuntimeError):
        sync.images.edit(model="gpt-image-1", prompt="p", image=("a.png", io.BytesIO(b"x"), "image/png"))
    client = openai.AsyncOpenAI(api_key="x")
    client.images._post = fake_apost
    with pytest.raises(RuntimeError):
        asyncio.run(client.images.edit(model="gpt-image-2", prompt="p", image=("a.png", io.BytesIO(b"x"), "image/png")))
    with pytest.raises(RuntimeError):
        asyncio.run(client.images.generate(model="dall-e-3", prompt="p"))
    assert seen == [("/images/generations", "gpt-image-2.6-flare"), ("/images/edits", "gpt-image-2.6-sunburst"),
                    ("/images/edits", "gpt-image-2.6-sunburst"), ("/images/generations", "dall-e-3")]


def test_unset_image_quality_becomes_medium_but_explicit_quality_is_kept():
    assert ai_models.adapt_image_edit({"model": "gpt-image-2", "prompt": "p"})["quality"] == "medium"
    assert ai_models.adapt_image_generate({"model": "gpt-image-2", "quality": "high"})["quality"] == "high"
    assert "quality" not in ai_models.adapt_image_generate({"model": "dall-e-3", "prompt": "p"})
