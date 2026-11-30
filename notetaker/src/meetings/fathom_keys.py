"""API keys from fathom's Settings page (stored there encrypted).

Inside fathom the ElevenLabs and Anthropic keys are entered in Settings, not in
the notetaker's env file. They are fetched from fathom's internal API (bearer
``internal_token``, Docker network only) when a real client is about to be
built, and kept in memory for a minute so a key changed in Settings is used
soon after. A key set in Settings wins; an empty one, or fathom being
unreachable, falls back to the env (``MEETINGS_SCRIBE__API_KEY``,
``MEETINGS_ANTHROPIC__API_KEY``). Key values are never logged.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

import httpx

from meetings.config import Settings

logger = logging.getLogger(__name__)
TTL_S = 60.0
_cache: dict[str, tuple[float, dict[str, str]]] = {}


def clear_cache() -> None:
    _cache.clear()


def fetch_keys(settings: Settings, *, get: Callable | None = None) -> dict[str, str]:
    """``{"elevenlabs_api_key": ..., "anthropic_api_key": ...}`` as set in fathom; {} if none."""
    if not settings.fathom_url or len(settings.internal_token) < 32:
        return {}
    url = settings.fathom_url.rstrip("/") + "/internal/notetaker/keys"
    now = time.monotonic()
    hit = _cache.get(url)
    if hit and now - hit[0] < TTL_S:
        return hit[1]
    try:
        response = (get or httpx.get)(
            url, headers={"Authorization": f"Bearer {settings.internal_token}"}, timeout=10
        )
        if response.status_code == 404:  # older fathom, or keys not offered
            keys: dict[str, str] = {}
        else:
            response.raise_for_status()
            data = response.json()
            keys = {k: v for k, v in data.items() if isinstance(v, str) and v.strip()}
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning(
            "could not read API keys from fathom (%s); using env keys", type(exc).__name__
        )
        return {}
    _cache[url] = (now, keys)
    return keys


def with_fathom_keys(settings: Settings, *, get: Callable | None = None) -> Settings:
    """``settings`` with the keys from fathom's Settings filled in where set."""
    keys = fetch_keys(settings, get=get)
    if not keys:
        return settings
    update = {}
    if keys.get("elevenlabs_api_key"):
        update["scribe"] = settings.scribe.model_copy(
            update={"api_key": keys["elevenlabs_api_key"]}
        )
    if keys.get("anthropic_api_key"):
        update["anthropic"] = settings.anthropic.model_copy(
            update={"api_key": keys["anthropic_api_key"]}
        )
    return settings.model_copy(update=update)
