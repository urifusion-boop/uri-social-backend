"""The per-feature OpenAI key resolver and its audit-log labelling.

Each feature can have its own key (its own OpenAI project → own usage dashboard,
rate limit and budget cap); an unset feature falls back to the shared key, so the
split can be rolled out one feature and one environment at a time by only changing
SSM. dev and prod read their own SSM values, so giving dev its own keys keeps
staging spend and rate limits off production.
"""
from app.core.config import settings
from app.core import ai_usage


def _set(name, value):
    object.__setattr__(settings, name, value)


def test_unset_features_fall_back_to_shared_key():
    _set("OPENAI_API_KEY", "sk-shared")
    for field in ("ADS_OPENAI_API_KEY", "OPENAI_KEY_ONEBOX", "OPENAI_KEY_CONTENT",
                  "OPENAI_KEY_INTEL", "OPENAI_KEY_IMAGE"):
        _set(field, "")
    for feature in ("onebox", "content", "ads", "intel", "image", "something-else"):
        assert settings.openai_key_for(feature) == "sk-shared"


def test_dedicated_key_wins_and_others_still_fall_back():
    _set("OPENAI_API_KEY", "sk-shared")
    _set("OPENAI_KEY_IMAGE", "sk-image")
    _set("OPENAI_KEY_ONEBOX", "")
    assert settings.openai_key_for("image") == "sk-image"
    assert settings.openai_key_for("onebox") == "sk-shared"
    _set("OPENAI_KEY_IMAGE", "")


def test_whitespace_only_key_is_treated_as_unset():
    _set("OPENAI_API_KEY", "sk-shared")
    _set("OPENAI_KEY_CONTENT", "   ")
    assert settings.openai_key_for("content") == "sk-shared"
    _set("OPENAI_KEY_CONTENT", "")


def test_jane_ads_property_matches_resolver():
    _set("OPENAI_API_KEY", "sk-shared")
    _set("ADS_OPENAI_API_KEY", "")
    assert settings.jane_ads_openai_key == "sk-shared"
    _set("ADS_OPENAI_API_KEY", "sk-ads")
    assert settings.jane_ads_openai_key == "sk-ads"
    assert settings.openai_key_for("ads") == "sk-ads"
    _set("ADS_OPENAI_API_KEY", "")


def test_key_label_names_the_feature():
    _set("OPENAI_API_KEY", "sk-shared")
    _set("OPENAI_KEY_ONEBOX", "sk-onebox")
    _set("OPENAI_KEY_IMAGE", "sk-image")
    assert ai_usage._key_label("sk-onebox") == "onebox"
    assert ai_usage._key_label("sk-image") == "image"
    assert ai_usage._key_label("sk-shared") == "main"
    assert ai_usage._key_label("sk-unknown") == "other"
    assert ai_usage._key_label("") == "other"
    _set("OPENAI_KEY_ONEBOX", "")
    _set("OPENAI_KEY_IMAGE", "")


def test_a_feature_sharing_the_shared_value_reads_as_main():
    # Before a feature is split out, its key equals the shared key → labelled main.
    _set("OPENAI_API_KEY", "sk-shared")
    _set("OPENAI_KEY_CONTENT", "")
    assert settings.openai_key_for("content") == "sk-shared"
    assert ai_usage._key_label(settings.openai_key_for("content")) == "main"
