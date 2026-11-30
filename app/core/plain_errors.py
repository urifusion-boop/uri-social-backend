"""
Error text a person can read.

Errors used to reach the screen as they were raised: Meta's replies with their codes
("ad creation: … (code=100, subcode=1815707)"), Python's own ("'NoneType' object has no
attribute 'get'"), OpenAI's JSON, a URL with a token in it. This module decides whether
a message is technical and, if it is, gives the plain sentence for what happened. The
original always goes to the logs, never to the person.

Messages we wrote for people (our own ValueErrors and HTTPExceptions) contain none of
the markers below and pass through untouched. The frontend applies the same rules
(src/utils/plainError.ts) to anything that still arrives technical.
"""
from __future__ import annotations

import re

# Text that only a developer could read.
_TECHNICAL = re.compile(
    "|".join([
        r"Traceback \(most recent call last\)", r'File "[^"]+", line \d+',
        r"NoneType", r"object has no attribute", r"not subscriptable", r"unexpected keyword argument",
        r"positional argument", r"invalid literal for", r"list index out of range",
        r"\[Errno -?\d+\]", r"ObjectId\(", r"\bE11000\b", r"\bpymongo\b", r"\bbotocore\b", r"\bhttpx\b",
        r"\bpydantic\b", r"errors\.pydantic\.dev",
        r"\(code=\d+", r"\bsubcode\b", r"error_subcode", r"fbtrace_id", r"\(#\d+\)",
        r"Error code: \d{3}", r"\binsufficient_quota\b", r"\brate_limit_exceeded\b",
        r"[{\[]\s*['\"][A-Za-z_]+['\"]\s*:",                 # a dict / JSON blob
        r"https?://\S*(?:access_token|graph\.facebook\.com|googleapis\.com|amazonaws\.com|localhost|127\.0\.0\.1)",
        r"(?:Client|Server) error '\d{3}", r"\bstatus[_ ]code\b", r"Internal Server Error",
        r"<!DOCTYPE|<html", r"^'[\w.]+'$",                    # a bare KeyError: 'brand_id'
        r"^[A-Z]\w+\(.*\)$",                                  # an exception's repr: ReadTimeout('')
        r"\b(?:ReadTimeout|ConnectTimeout|WriteTimeout|PoolTimeout|ConnectError)\b",
        r"Error validating access token", r"has not authorized application",
    ]),
    re.IGNORECASE | re.MULTILINE,
)
# Exception names (KeyError, OAuthException, …). Case matters here — case-insensitively it
# would also match ordinary words — so it is checked on its own.
_EXCEPTION_NAME = re.compile(r"\b[A-Z][A-Za-z]+(?:Error|Exception)\b")

SERVER = "Something went wrong on our side. Please try again; if it keeps happening, contact support."
REQUEST = "That couldn't be done. Please check the details and try again."

# (pattern, plain sentence) — first match wins. Ordered from the most specific.
_KINDS: list[tuple[re.Pattern, str]] = [(re.compile(p, re.IGNORECASE), m) for p, m in [
    (r"insufficient_quota|rate_limit_exceeded|\bopenai\b|Error code: 429|model_not_found|context_length_exceeded",
     "Our AI is busy right now. Please try again in a few minutes."),
    (r"Error validating access token|session has (?:expired|been invalidated)|has not authorized application"
     r"|\(code=190\b|OAuthException.*190",
     "Your Facebook connection has expired. Reconnect it in Connected Accounts, then try again."),
    (r"invalid_grant|Token has been expired or revoked",
     "Your Google connection has expired. Reconnect Google, then try again."),
    (r"timed? ?out|ReadTimeout|ConnectTimeout|TimeoutError|deadline exceeded",
     "That took too long to respond. Please try again."),
    (r"ConnectError|Connection (?:refused|reset)|Name or service not known|RemoteProtocolError"
     r"|ServerDisconnected|getaddrinfo|ENOTFOUND|ECONNRESET|Temporary failure in name resolution",
     "We couldn't reach a service we depend on. Please try again in a moment."),
    (r"E11000|DuplicateKeyError", "That already exists."),
    (r"graph\.facebook|OAuthException|fbtrace|\(#\d+\)|error_subcode|\bsubcode\b|\bfacebook\b|\binstagram\b",
     "Facebook didn't accept the request. Please try again; if it keeps happening, reconnect the "
     "account in Connected Accounts or contact support."),
    (r"googleads|GoogleAdsFailure|googleapis|PERMISSION_DENIED",
     "Google didn't accept the request. Please try again; if it keeps happening, reconnect Google "
     "or contact support."),
    (r"tiktok", "TikTok didn't accept the request. Please try again; if it keeps happening, contact support."),
    (r"paystack|stripe|flutterwave",
     "The payment service had a problem. Please try again in a few minutes."),
    (r"cloudinary|botocore|NoSuchKey|\bS3\b|amazonaws",
     "We couldn't save or load the file. Please try again."),
]]

# Meta's own sentence for the person, when a raw reply carries one.
_META_USER_MSG = re.compile(r"""error_user_msg['"]?\s*[:=]\s*['"]([^'"]{8,300})['"]""")


def is_technical(text: object) -> bool:
    if not isinstance(text, str) or not text.strip():
        return False
    return bool(_TECHNICAL.search(text) or _EXCEPTION_NAME.search(text))


def plain(text: object, status: int = 500) -> str:
    """The sentence to show for `text`: unchanged if a person can already read it."""
    if isinstance(text, str) and text.strip() and not is_technical(text):
        return text
    raw = text if isinstance(text, str) else ""
    said = _META_USER_MSG.search(raw)
    if said:
        return f"Facebook said: {said.group(1).rstrip('.')}."
    for pattern, sentence in _KINDS:
        if pattern.search(raw):
            return sentence
    return SERVER if status >= 500 else REQUEST


def plain_detail(detail, status: int):
    """An HTTPException detail with technical text replaced; structured details keep their
    shape, only their message-like strings are cleaned."""
    if isinstance(detail, str):
        return plain(detail, status)
    if isinstance(detail, dict):
        return {k: (plain(v, status) if k in _MESSAGE_KEYS and isinstance(v, str) else v)
                for k, v in detail.items()}
    return detail


_MESSAGE_KEYS = {"message", "detail", "error", "reason", "responseMessage"}
