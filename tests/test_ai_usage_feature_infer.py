"""Feature attribution falls back to the call stack when no HTTP request set it,
so background-worker / webhook OpenAI calls are no longer logged as 'unknown'."""
from app.core import ai_usage


def test_feature_for_path_maps_known_modules():
    cases = {
        "/app/image_lab/service.py": "image",
        "/app/agents/visual_engine_v2/routers/x.py": "image",
        "/srv/app/agents/jane_ads/creative.py": "ads",
        "/app/agents/social_media_manager/services/carousel_generation_service.py": "content",
        "/app/agents/brand_intel/look.py": "intel",
        "/app/agents/competitors/discovery.py": "intel",
        "/app/agents/market_intelligence/clustering.py": "intel",
        "/app/agents/inbox/llm.py": "onebox",
        "/app/agents/catalog/embeddings.py": "onebox",
        "/app/agents/checkout/shop.py": "onebox",
    }
    for path, feature in cases.items():
        assert ai_usage._feature_for_path(path) == feature


def test_feature_for_path_unknown_for_unrelated():
    assert ai_usage._feature_for_path("/app/core/config.py") is None
    assert ai_usage._feature_for_path("/usr/lib/python3/openai/resources/chat.py") is None
    assert ai_usage._feature_for_path("") is None


def test_infer_feature_from_a_known_module(tmp_path):
    # A function defined in a file whose path contains an app-feature fragment
    # should be attributed to that feature when it is on the stack.
    src = tmp_path / "image_lab"
    src.mkdir()
    f = src / "service.py"
    f.write_text("def caller(fn):\n    return fn()\n")
    ns: dict = {}
    exec(compile(f.read_text(), str(f), "exec"), ns)
    assert ns["caller"](ai_usage._infer_feature) == "image"


def test_infer_feature_unknown_outside_app():
    # Called straight from this test file (not an app-feature path).
    assert ai_usage._infer_feature() == "unknown"
