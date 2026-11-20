"""Platform adapters: everything platform-specific about being in a call."""

from __future__ import annotations

from meetings.bot.adapters.base import MeetingAdapter


def adapter_for(url: str) -> MeetingAdapter:
    from meetings.bot.adapters.meet import MeetAdapter

    for adapter in (MeetAdapter(),):
        if adapter.matches(url):
            return adapter
    raise ValueError(f"no adapter for {url!r} (supported: Google Meet)")
