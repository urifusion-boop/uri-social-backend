"""V2 vs V3 comparison endpoint: the V2 side used to call a method that never existed."""
import asyncio

import pytest
from fastapi import HTTPException

from app.agents.social_media_manager.routers import v3_test_router as r
from app.domain.responses.uri_response import UriResponse

mongomock_motor = pytest.importorskip("mongomock_motor")


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _setup(monkeypatch, v2_ok=True):
    db = mongomock_motor.AsyncMongoMockClient()["v3_compare_test"]
    _run(db["brand_profiles"].insert_one({"user_id": "u1", "brand_name": "Acme", "logo_url": None}))
    calls = {}

    async def v2(**kw):
        calls["v2"] = kw
        if not v2_ok:
            return UriResponse.error_response("out of credit")
        return UriResponse.get_single_data_response("platform_image", {"image_url": "https://x/v2.png", "prompt_used": "p2"})

    async def v3(**kw):
        calls["v3"] = kw
        return UriResponse.get_single_data_response("v3_image_generation", {
            "draft_id": "d3", "image_url": "https://x/v3.png", "v3_metadata": {"prompt": "prompt three", "blocks_used": ["a"]}})

    monkeypatch.setattr(r.ImageContentService, "_generate_platform_image", staticmethod(v2))
    monkeypatch.setattr(r.V3ImageContentService, "generate_image_for_draft_v3", staticmethod(v3))
    monkeypatch.setattr(r, "track_event", lambda *a, **k: None)
    return db, calls


def test_compare_generates_both_and_saves_the_record(monkeypatch):
    db, calls = _setup(monkeypatch)
    res = _run(r.compare_v2_vs_v3("Summer sale", "instagram", None, current_user={"userId": "u1"}, db=db))
    data = res["responseData"]
    assert data["v2_result"]["image_url"] == "https://x/v2.png"
    assert data["v3_result"]["image_url"] == "https://x/v3.png"
    assert calls["v2"]["platform"] == "instagram" and calls["v2"]["seed_content"] == "Summer sale"
    assert calls["v2"]["brand_context"]["brand_name"] == "Acme"
    saved = _run(db["v3_test_generations"].find_one({"comparison_id": data["comparison_id"]}))
    assert saved["v2_image_url"] == "https://x/v2.png" and saved["v3_prompt"] == "prompt three"


def test_a_failed_side_is_named_and_nothing_is_saved(monkeypatch):
    db, _ = _setup(monkeypatch, v2_ok=False)
    with pytest.raises(HTTPException) as e:
        _run(r.compare_v2_vs_v3("Summer sale", "instagram", None, current_user={"userId": "u1"}, db=db))
    assert e.value.status_code == 502 and e.value.detail.startswith("V2 generation failed")
    assert _run(db["v3_test_generations"].count_documents({})) == 0


def test_no_code_calls_the_missing_method():
    import pathlib
    root = pathlib.Path(r.__file__).parents[3]
    hits = [str(p) for p in root.rglob("*.py") if "ImageContentService.generate_image_for_draft(" in p.read_text()]
    assert hits == []
