"""The interface every platform adapter implements (spec §3.1)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

JoinStatus = Literal["lobby", "in_call", "denied"]
EndStatus = Literal["ended", "removed"]


class BotSignedOut(RuntimeError):
    """The bot's browser profile is no longer signed in; a human must sign it in."""


class AdapterError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class ChatMessage:
    id: str
    author: str
    text: str
    from_bot: bool


class MeetingAdapter(Protocol):
    platform: str

    def matches(self, url: str) -> bool: ...

    async def open(self, page, url: str, display_name: str) -> JoinStatus:
        """Open the link with mic and camera off and ask to join.

        ``in_call`` means the bot got in without anyone admitting it."""

    async def admission(self, page) -> JoinStatus: ...

    async def keep_devices_off(self, page) -> None:
        """Camera and microphone off while in the call (called every sample)."""

    async def post_chat(self, page, text: str) -> None: ...

    async def chat_messages(self, page) -> list[ChatMessage]: ...

    async def roster(self, page) -> list[str]:
        """Display names of everyone in the call except the bot."""

    async def active_speakers(self, page) -> list[str]: ...

    async def has_ended(self, page) -> EndStatus | None: ...

    async def leave(self, page) -> None: ...
