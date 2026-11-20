"""The LLM backend for notes: Claude with structured outputs.

Same commitments as the monitor's judge: the response shape is enforced by a
JSON schema rather than by asking nicely; a refusal, truncation or API error is
raised as :class:`NotesUnavailable` and stored as an error — never as empty or
partial notes that someone might mistake for "nothing was decided".
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Protocol

from meetings.config import AnthropicSettings


class NotesUnavailable(RuntimeError):
    pass


@dataclass(slots=True)
class LlmReply:
    data: dict
    model: str
    input_tokens: int = 0
    output_tokens: int = 0


class NotesBackend(Protocol):
    def complete(
        self, *, model: str, system: str, prompt: str, schema: dict, max_tokens: int, effort: str
    ) -> LlmReply: ...


class AnthropicNotesBackend:
    """Claude via the official SDK.

    Sonnet 5.5 requests use the server-side refusal fallback, so a request the
    model declines is re-run on a fallback model inside the same call rather
    than failing outright.
    """

    _FALLBACK_MODELS = {"claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-2"}

    def __init__(self, settings: AnthropicSettings) -> None:
        self.settings = settings
        self._client = None

    def _anthropic(self):
        if self._client is None:
            import anthropic

            kwargs: dict[str, Any] = {
                "timeout": self.settings.timeout_seconds,
                "max_retries": self.settings.max_retries,
            }
            # Unset is fine: the SDK falls back to ANTHROPIC_API_KEY or a profile.
            if self.settings.api_key:
                kwargs["api_key"] = self.settings.api_key
            self._client = anthropic.Anthropic(**kwargs)
        return self._client

    def complete(
        self, *, model: str, system: str, prompt: str, schema: dict, max_tokens: int, effort: str
    ) -> LlmReply:
        import anthropic

        request: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": prompt}],
            "output_config": {
                "effort": effort,
                "format": {"type": "json_schema", "schema": schema},
            },
        }
        try:
            if model in self._FALLBACK_MODELS:
                response = self._anthropic().beta.messages.create(
                    betas=["server-side-fallback-2026-07-01"], fallbacks="default", **request
                )
            else:
                response = self._anthropic().messages.create(**request)
        except anthropic.APIError as exc:
            raise NotesUnavailable(f"anthropic API error: {exc}") from exc

        if response.stop_reason == "refusal":
            raise NotesUnavailable("the model declined to summarise this meeting")
        if response.stop_reason == "max_tokens":
            raise NotesUnavailable("notes truncated; raise meetings.llm.max_output_tokens")
        text = next((b.text for b in response.content if b.type == "text"), "")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise NotesUnavailable("model returned malformed JSON") from exc
        return LlmReply(
            data=data,
            model=getattr(response, "model", model),
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )
