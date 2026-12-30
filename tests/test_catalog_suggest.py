"""Jane suggesting tags/attributes for a product on upload. The OpenAI call is faked, so the test
covers only the prompt plumbing and the cleaning (lowercasing, dedupe, caps, empty paths) — no credit."""
import asyncio
from types import SimpleNamespace

import pytest

from app.agents.catalog import suggest
from app.services.AIService import AIService


def run(c):
    return asyncio.get_event_loop().run_until_complete(c)


def _completion(tags, attrs, refusal=None):
    parsed = suggest._Suggestion(tags=tags, attributes=[suggest._Attr(name=n, value=v) for n, v in attrs])
    msg = SimpleNamespace(parsed=parsed, refusal=refusal)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


@pytest.fixture
def captured(monkeypatch):
    box = {}

    def build(model, messages, temperature):
        box["model"], box["messages"] = model, messages
        return SimpleNamespace(model=model, messages=messages, temperature=temperature)

    async def complete(req, response_model=None):
        return box["ret"]

    monkeypatch.setattr(AIService, "build_ai_model", staticmethod(build))
    monkeypatch.setattr(AIService, "structured_chat_completion", staticmethod(complete))
    return box


def test_tags_and_attributes_are_cleaned_and_deduped(captured):
    captured["ret"] = _completion(
        ["Moisturiser", "moisturiser", "For Dry Skin", ""],
        [("Material", "Shea butter"), ("material", "ignored dup"), ("Size", "200ml"), ("", "x")])
    out = run(suggest.suggest_attributes("Nivea Soft Cream", "A rich cream", "Creams"))
    assert out["tags"] == ["moisturiser", "for dry skin"]           # lowercased, deduped, blanks dropped
    assert out["attributes"] == {"Material": "Shea butter", "Size": "200ml"}   # dup key + blank dropped


def test_a_photo_is_sent_to_the_model_when_given(captured):
    captured["ret"] = _completion(["bag"], [])
    run(suggest.suggest_attributes("Tote", "", "Bags", image_url="https://img.example/tote.jpg"))
    user_content = captured["messages"][1]["content"]
    assert any(p.get("type") == "image_url" for p in user_content)


def test_no_photo_means_text_only(captured):
    captured["ret"] = _completion(["bag"], [])
    run(suggest.suggest_attributes("Tote", "", "Bags"))
    user_content = captured["messages"][1]["content"]
    assert all(p.get("type") != "image_url" for p in user_content)


def test_an_empty_name_asks_the_model_for_nothing(captured):
    captured["ret"] = _completion(["should not be used"], [])
    assert run(suggest.suggest_attributes("   ")) == {"tags": [], "attributes": {}}
    assert "messages" not in captured      # the model was never called


def test_an_ai_error_degrades_to_empty(captured):
    captured["ret"] = {"error": "quota"}
    assert run(suggest.suggest_attributes("Tote", "", "Bags")) == {"tags": [], "attributes": {}}


def test_a_refusal_degrades_to_empty(captured):
    captured["ret"] = _completion(["x"], [], refusal="no")
    assert run(suggest.suggest_attributes("Tote")) == {"tags": [], "attributes": {}}


# ── Jane suggests a label per photo, so she can send the exact colour/design asked for ───────────

def _labels(labels, refusal=None):
    msg = SimpleNamespace(parsed=suggest._Labels(labels=labels), refusal=refusal)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


G = "https://img.example/watch-gold.jpg"
S = "https://img.example/watch-silver.jpg"


def test_photo_labels_align_to_the_photos_and_are_cleaned(captured):
    captured["ret"] = _labels(["Gold", "silver", "ignored extra"])
    out = run(suggest.suggest_image_labels("Female wristwatch", "Watches", [G, S]))
    assert out["labels"] == {"0": "gold", "1": "silver"}          # lowercased, aligned, extras past the photos dropped
    # every photo is sent to the vision model, in order
    imgs = [p for p in captured["messages"][1]["content"] if p.get("type") == "image_url"]
    assert [p["image_url"]["url"] for p in imgs] == [G, S]


def test_a_non_distinct_photo_label_is_dropped(captured):
    captured["ret"] = _labels(["main", "red"])
    assert run(suggest.suggest_image_labels("Tee", "Shirts", [G, S]))["labels"] == {"1": "red"}


def test_fewer_than_two_photos_needs_no_labels(captured):
    assert run(suggest.suggest_image_labels("Watch", "Watches", [G])) == {"labels": {}}
    assert "messages" not in captured      # the model was never called for a single photo


def test_label_suggestion_degrades_to_empty_on_error(captured):
    captured["ret"] = {"error": "quota"}
    assert run(suggest.suggest_image_labels("Watch", "Watches", [G, S])) == {"labels": {}}
