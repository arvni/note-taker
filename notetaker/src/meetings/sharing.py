"""Signed, expiring share links (spec §6.3).

``<uid>.<expires unix>.<HMAC-SHA256(secret, "uid.expires")>``. Nothing is
stored: the signature is the authorisation, the expiry is inside the signed
part, and rotating ``MEETINGS_SHARE_LINK_SECRET`` revokes every link at once.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import time

MIN_SECRET_LENGTH = 32
_UID = re.compile(r"^[0-9a-f]{32}$")


class ShareLinkInvalid(ValueError):
    pass


class ShareLinksDisabled(RuntimeError):
    pass


def _check_secret(secret: str) -> bytes:
    if len(secret) < MIN_SECRET_LENGTH:
        raise ShareLinksDisabled(
            f"MEETINGS_SHARE_LINK_SECRET must be at least {MIN_SECRET_LENGTH} characters"
        )
    return secret.encode()


def _sign(key: bytes, payload: str) -> str:
    digest = hmac.new(key, payload.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def make_token(uid: str, secret: str, ttl_days: int, *, now: float | None = None) -> str:
    key = _check_secret(secret)
    expires = int((now if now is not None else time.time()) + ttl_days * 86_400)
    payload = f"{uid}.{expires}"
    return f"{payload}.{_sign(key, payload)}"


def verify_token(token: str, secret: str, *, now: float | None = None) -> str:
    """Return the meeting uid, or raise :class:`ShareLinkInvalid`."""
    try:
        key = _check_secret(secret)
    except ShareLinksDisabled as exc:
        raise ShareLinkInvalid("share links are disabled") from exc
    parts = token.split(".")
    if len(parts) != 3 or not _UID.match(parts[0]) or not parts[1].isdigit():
        raise ShareLinkInvalid("malformed link")
    uid, expires, signature = parts
    if not hmac.compare_digest(signature, _sign(key, f"{uid}.{expires}")):
        raise ShareLinkInvalid("bad signature")
    if int(expires) < (now if now is not None else time.time()):
        raise ShareLinkInvalid("link expired")
    return uid


def share_url(base_url: str, uid: str, secret: str, ttl_days: int) -> str:
    return f"{base_url.rstrip('/')}/share/{make_token(uid, secret, ttl_days)}"
