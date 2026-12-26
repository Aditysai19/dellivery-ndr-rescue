"""Ops console login sessions and customer-chat access tokens (stdlib only).

* Ops session cookie: base64url(JSON {sub, exp}) + "." + HMAC-SHA256 signature.
  The cookie is HttpOnly, SameSite=Lax and signed with `session_secret`.
* Customer chat link: `/chat/{conversation_id}#t=<token>`; the token stays in
  the URL fragment (never sent in HTTP logs) and JS sends it as `X-Chat-Token`.
  The API checks an HMAC over the conversation id, so ids cannot be guessed.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import datetime

from .clock import ensure_utc, now_utc
from .config import Settings

OPS_COOKIE_NAME = "ndr_ops_session"
SESSION_DOMAIN = b"ndr.ops.session.v1:"
CHAT_DOMAIN = b"ndr.chat.token.v1:"


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def _secret_bytes(settings: Settings) -> bytes:
    return settings.session_secret.get_secret_value().encode("utf-8")


def chat_token(conversation_id: int, settings: Settings) -> str:
    """Deterministic, unguessable access token for one customer chat thread."""
    message = CHAT_DOMAIN + str(int(conversation_id)).encode("ascii")
    digest = hmac.new(_secret_bytes(settings), message, hashlib.sha256).digest()
    return _b64e(digest)[:32]


def verify_chat_token(conversation_id: int, token: str | None, settings: Settings) -> bool:
    if not token or not isinstance(token, str):
        return False
    expected = chat_token(conversation_id, settings)
    return hmac.compare_digest(token, expected)


def make_session_token(
    username: str, settings: Settings, *, now: datetime | None = None
) -> str:
    now = ensure_utc(now or now_utc())
    payload = {
        "sub": username,
        "exp": int(now.timestamp()) + int(settings.ops_session_ttl_hours) * 3600,
    }
    raw = _b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signature = hmac.new(
        _secret_bytes(settings), SESSION_DOMAIN + raw.encode("ascii"), hashlib.sha256
    ).digest()
    return f"{raw}.{_b64e(signature)}"


def verify_session_token(
    token: str | None, settings: Settings, *, now: datetime | None = None
) -> str | None:
    """Return the session username when the cookie is valid and unexpired."""
    if not token or not isinstance(token, str) or token.count(".") != 1:
        return None
    raw, signature = token.rsplit(".", 1)
    if not raw or not signature or len(token) > 2048:
        return None
    expected = _b64e(
        hmac.new(
            _secret_bytes(settings), SESSION_DOMAIN + raw.encode("ascii"), hashlib.sha256
        ).digest()
    )
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        payload = json.loads(_b64d(raw).decode("utf-8"))
        sub = str(payload["sub"])
        exp = int(payload["exp"])
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return None
    now_ts = int(ensure_utc(now or now_utc()).timestamp())
    if exp <= now_ts:
        return None
    if not hmac.compare_digest(sub, settings.ops_username):
        return None
    return sub


def check_ops_credentials(username: str, password: str, settings: Settings) -> bool:
    """Constant-time comparison against the configured ops username/password."""
    expected_user = settings.ops_username
    expected_password = settings.ops_password.get_secret_value()
    user_ok = hmac.compare_digest(str(username).encode("utf-8"), expected_user.encode("utf-8"))
    pass_ok = hmac.compare_digest(str(password).encode("utf-8"), expected_password.encode("utf-8"))
    return bool(user_ok and pass_ok)


__all__ = [
    "OPS_COOKIE_NAME",
    "chat_token",
    "check_ops_credentials",
    "make_session_token",
    "verify_chat_token",
    "verify_session_token",
]
