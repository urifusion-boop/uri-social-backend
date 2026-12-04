"""Which AI models we use, and where.

Three places:
  1. this backend's source, scanned at run time (so a new model in code is picked up with no edit here)
  2. this backend's settings whose name contains MODEL (models chosen per environment in SSM)
  3. our other services, which run elsewhere and can't be scanned from here (OTHER_SERVICES)
"""
from __future__ import annotations

import io
import re
import tokenize
from pathlib import Path

MODEL_ID = re.compile(
    r"(gpt-[a-z0-9.\-]+|o[134](?:-[a-z0-9.\-]+)?|whisper-[a-z0-9.\-]+|dall-e-[23]|tts-1(?:-hd)?"
    r"|text-embedding-[a-z0-9.\-]+|chatgpt-[a-z0-9.\-]+|gemini-[a-z0-9.\-]+|imagen-[a-z0-9.\-]+|veo-[a-z0-9.\-]+)"
)

# Python 3.12+ splits f-strings into FSTRING_START / FSTRING_MIDDLE / FSTRING_END tokens.
_STRING_TOKENS = {tokenize.STRING, getattr(tokenize, "FSTRING_MIDDLE", tokenize.STRING)}

APP_DIR = Path(__file__).resolve().parents[1]  # .../app

# Files whose model names are lookup tables (old name -> replacement, price lists), not calls.
SKIP_FILES = (
    "core/ai_models.py",
    "agents/inbox/onebox.py",
    "agents/inbox/evals/runner.py",
    "agents/inbox/llm.py",
    "model_watch/",
)

# Strings that look like model ids but are our own labels, never sent to a provider.
NOT_MODELS = {
    "gpt-image-1-edit", "gpt-image-2-edit",  # image_content_service.py: which edit path produced an image
}

# Our other services. Update this list when one of them changes model (each line says where).
OTHER_SERVICES: dict[str, dict[str, str]] = {
    "whatsapp-agent": {
        "gpt-4o-mini": "app/services (chat, flows, Jane intelligence)",
        "gpt-4o": "app/services/image_content_service.py, AIService.py",
        "gpt-5.5": "app/services (conversation model)",
        "gpt-image-2": "app/services/image_content_service.py",
        "gpt-image-1.5": "app/services/image_content_service.py (fallback)",
        "gpt-image-1": "app/services/image_content_service.py (fallback)",
        "dall-e-2": "app/services/image_content_service.py (fallback)",
        "imagen-4.0-ultra-generate-001": "app/services/image_content_service.py (fallback)",
        "text-embedding-3-small": "app/services (embeddings)",
        "text-embedding-ada-002": "app/services (embeddings)",
    },
    "jane-whatsapp-reply": {
        "gpt-4o-mini": "app/services/reply_engine.py",
    },
    "shiplog-backend": {
        "gpt-5.5": "src (AI features)",
        "gpt-5.4": "src (AI features)",
        "whisper-1": "src (voice note transcription)",
    },
}


def normalise(raw: str) -> str | None:
    """A model id from a string literal, or None if the literal isn't one."""
    value = raw.strip().lower()
    if "/" in value:  # "openai/gpt-4o", "models/gemini-2.5-flash"
        value = value.rsplit("/", 1)[-1]
    return value if MODEL_ID.fullmatch(value) and value not in NOT_MODELS else None


def scan_source(root: Path = APP_DIR) -> dict[str, list[str]]:
    """{model: ["app/x.py:12", ...]} for every string literal in the code that is a model id."""
    found: dict[str, list[str]] = {}
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if any(rel.startswith(s) or rel.endswith(s) for s in SKIP_FILES) or "/tests/" in f"/{rel}":
            continue
        try:
            tokens = tokenize.generate_tokens(io.StringIO(path.read_text(encoding="utf-8")).readline)
            for tok in tokens:
                if tok.type not in _STRING_TOKENS:
                    continue
                body = tok.string
                if tok.type == tokenize.STRING:
                    body = re.sub(r"^[a-zA-Z]*", "", body).strip("\"'")
                model = normalise(body)
                if model:
                    found.setdefault(model, []).append(f"app/{rel}:{tok.start[0]}")
        except (tokenize.TokenError, SyntaxError, UnicodeDecodeError):
            continue
    return found


def scan_settings(settings_obj=None) -> dict[str, list[str]]:
    if settings_obj is None:
        from app.core.config import settings as settings_obj
    found: dict[str, list[str]] = {}
    for name in sorted(type(settings_obj).model_fields):
        if "MODEL" not in name:
            continue
        value = getattr(settings_obj, name, None)
        if isinstance(value, str):
            model = normalise(value)
            if model:
                found.setdefault(model, []).append(f"setting {name}")
    return found


def _runtime_targets(model: str) -> list[str]:
    try:
        from app.core import ai_models
    except ImportError:  # the model adapter isn't on this branch
        return [model]
    fn = getattr(ai_models, "runtime_targets", None)
    if fn is None:
        return [ai_models.current(model)] if hasattr(ai_models, "current") else [model]
    return fn(model)


def collect() -> dict[str, dict[str, list[str]]]:
    """{model: {service: [where, ...]}} across this backend and our other services."""
    usage: dict[str, dict[str, list[str]]] = {}
    for source in (scan_source(), scan_settings()):
        for model, where in source.items():
            targets = _runtime_targets(model)
            if targets == [model]:
                usage.setdefault(model, {}).setdefault("uri-social-backend", []).extend(where)
                continue
            # app/core/ai_models.install() reroutes retired names at start-up: report the model
            # the call really reaches, and keep the name the code was written with.
            for target in targets:
                usage.setdefault(target, {}).setdefault("uri-social-backend", []).extend(
                    f"{w} (written as {model})" for w in where)
    for service, models in OTHER_SERVICES.items():
        for model, where in models.items():
            usage.setdefault(model, {}).setdefault(service, []).append(where)
    return usage
