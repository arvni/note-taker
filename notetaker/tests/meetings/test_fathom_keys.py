"""API keys from fathom's Settings, with the env as fallback."""

from __future__ import annotations

import httpx
import pytest

from meetings import fathom_keys
from meetings.config import AnthropicSettings, ScribeSettings, Settings

TOKEN = "t" * 32


@pytest.fixture(autouse=True)
def _fresh_cache():
    fathom_keys.clear_cache()
    yield
    fathom_keys.clear_cache()


def settings(**kw) -> Settings:
    base = {
        "fathom_url": "http://server:8080/",
        "internal_token": TOKEN,
        "scribe": ScribeSettings(api_key="env-el"),
        "anthropic": AnthropicSettings(api_key="env-an"),
    }
    return Settings(_env_file=None, **{**base, **kw})


class Answer:
    def __init__(self, status=200, body=None):
        self.status_code, self._body = status, body or {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("bad", request=None, response=None)


def test_settings_keys_win_and_missing_ones_keep_env():
    calls = []

    def get(url, headers, timeout):
        calls.append((url, headers))
        return Answer(body={"elevenlabs_api_key": "ui-el"})

    s = fathom_keys.with_fathom_keys(settings(), get=get)
    assert s.scribe.api_key == "ui-el" and s.anthropic.api_key == "env-an"
    assert calls == [
        ("http://server:8080/internal/notetaker/keys", {"Authorization": f"Bearer {TOKEN}"})
    ]
    fathom_keys.with_fathom_keys(settings(), get=get)
    assert len(calls) == 1  # cached for a minute


@pytest.mark.parametrize(
    "get",
    [
        lambda *a, **k: Answer(status=404),
        lambda *a, **k: Answer(status=500),
        lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("down")),
    ],
)
def test_unreachable_or_old_fathom_uses_env(get):
    s = fathom_keys.with_fathom_keys(settings(), get=get)
    assert (s.scribe.api_key, s.anthropic.api_key) == ("env-el", "env-an")


def test_outside_fathom_nothing_is_fetched():
    def get(*a, **k):
        raise AssertionError("must not call")

    assert fathom_keys.with_fathom_keys(settings(fathom_url=""), get=get).scribe.api_key == "env-el"
    assert fathom_keys.with_fathom_keys(settings(internal_token="short"), get=get)
