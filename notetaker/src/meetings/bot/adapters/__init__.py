"""Platform adapters: everything platform-specific about being in a call."""

from __future__ import annotations

from meetings.bot.adapters.base import MeetingAdapter


def all_adapters() -> list[MeetingAdapter]:
    from meetings.bot.adapters.meet import MeetAdapter
    from meetings.bot.adapters.teams import TeamsAdapter
    from meetings.bot.adapters.zoom import ZoomAdapter

    return [MeetAdapter(), TeamsAdapter(), ZoomAdapter()]


def adapter_for(url: str) -> MeetingAdapter:
    for adapter in all_adapters():
        if adapter.matches(url):
            return adapter
    raise ValueError(f"no adapter for {url!r} (supported: Google Meet, Microsoft Teams, Zoom)")


def needs_account(platform: str) -> bool:
    """Whether the bot joins this platform with a signed-in account (else as a guest)."""
    return any(a.platform == platform and getattr(a, "needs_account", True) for a in all_adapters())
