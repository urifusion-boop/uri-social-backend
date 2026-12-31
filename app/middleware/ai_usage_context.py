"""
Sets the per-request context the AI usage audit log reads: which user made the
request and which feature (route) it was. The wrappers in app/core/ai_usage.py
pick these up via contextvars, so every OpenAI call made while serving the
request is attributed to the right person and feature.

Best-effort only: it never rejects a request, and it never does auth itself —
the real guards still run. If the token is missing or odd, the call is still
logged, just with user=None.
"""
from __future__ import annotations

import re
from starlette.middleware.base import BaseHTTPMiddleware

from app.core import ai_usage
from app.core.auth_handler import decode_jwt

# Collapse ids in the path so the feature label groups well
# (…/orders/4f3c-… and …/orders/9a1b-… both become …/orders/:id).
_UUIDISH = re.compile(r"/[0-9a-f]{8,}(?:-[0-9a-f-]+)?(?=/|$)", re.I)
_LONGNUM = re.compile(r"/\d{4,}(?=/|$)")


def _feature(path: str) -> str:
    p = _UUIDISH.sub("/:id", path or "")
    p = _LONGNUM.sub("/:id", p)
    return p.strip("/") or "root"


class AiUsageContextMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        try:
            # Fresh context per request (contextvars default to None otherwise).
            ai_usage.ctx_user_id.set(None)
            ai_usage.ctx_user_email.set(None)
            ai_usage.ctx_workspace.set(None)
            ai_usage.ctx_feature.set(_feature(request.url.path))

            auth = request.headers.get("authorization") or ""
            if auth.lower().startswith("bearer "):
                payload = decode_jwt(auth.split(" ", 1)[1].strip())
                claims = (payload or {}).get("claims") or {}
                if claims.get("userId"):
                    ai_usage.ctx_user_id.set(claims.get("userId"))
                if claims.get("email"):
                    ai_usage.ctx_user_email.set(claims.get("email"))
            ws = request.headers.get("x-workspace-id") or request.query_params.get("workspace_id")
            if ws:
                ai_usage.ctx_workspace.set(ws)
        except Exception:
            pass
        return await call_next(request)
