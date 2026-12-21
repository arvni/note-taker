"""The consent state machine (spec §3.4.1). Pure: events in, actions out.

``joining → waiting_in_lobby → awaiting_consent → recording → (ended)``
with end states ``not_admitted``, ``consent_declined``,
``stopped_by_attendee`` and ``captured`` (the meeting finished normally).

* Gate 1: the host admitted the bot from the lobby. That click is consent.
* Gate 2: the bot got in *without* anyone admitting it. By default it records
  straight away and announces it (``consent_method`` "joined"). With
  ``require_chat_allow_if_auto_admitted`` it instead records only after a
  person replies with an allow word, and leaves if nobody does within
  ``consent_wait_minutes``.
* Anyone can stop it at any time. Removing the bot counts as a stop.

Words are matched strictly. An allow must be the whole message (``allow``,
not "I won't allow this"), from a person, and posted after the request. A
stop phrase counts anywhere in a message, except very short ones (``no``),
which must be the whole message, so "I know" never stops a meeting.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from enum import StrEnum

from meetings.config import MeetingsPolicy


class State(StrEnum):
    JOINING = "joining"
    WAITING_IN_LOBBY = "waiting_in_lobby"
    AWAITING_CONSENT = "awaiting_consent"
    RECORDING = "recording"
    # end states
    NOT_ADMITTED = "not_admitted"
    CONSENT_DECLINED = "consent_declined"
    STOPPED_BY_ATTENDEE = "stopped_by_attendee"
    CAPTURED = "captured"


END_STATES = {
    State.NOT_ADMITTED,
    State.CONSENT_DECLINED,
    State.STOPPED_BY_ATTENDEE,
    State.CAPTURED,
}


# --------------------------------------------------------------------- events
@dataclass(frozen=True, slots=True)
class InLobby:
    pass


@dataclass(frozen=True, slots=True)
class Admitted:
    automatically: bool  # True: nobody clicked "admit" (Gate 2 applies)


@dataclass(frozen=True, slots=True)
class Denied:
    pass


@dataclass(frozen=True, slots=True)
class Chat:
    author: str
    text: str
    from_bot: bool = False


@dataclass(frozen=True, slots=True)
class Roster:
    others: tuple[str, ...]  # everyone except the bot
    joined: tuple[str, ...] = ()  # new since the last roster


@dataclass(frozen=True, slots=True)
class Removed:
    pass


@dataclass(frozen=True, slots=True)
class MeetingEnded:
    pass


@dataclass(frozen=True, slots=True)
class Tick:
    pass


Event = InLobby | Admitted | Denied | Chat | Roster | Removed | MeetingEnded | Tick


# -------------------------------------------------------------------- actions
@dataclass(frozen=True, slots=True)
class PostNotice:
    kind: str  # consent_request | recording | stopped


@dataclass(frozen=True, slots=True)
class StartRecording:
    pass


@dataclass(frozen=True, slots=True)
class StopRecording:
    keep: bool


@dataclass(frozen=True, slots=True)
class Leave:
    reason: str


Action = PostNotice | StartRecording | StopRecording | Leave


# ----------------------------------------------------------------- matching
_DROP = re.compile(r"[\s​-‏؜«»\"'“”‘’.,!?؟،؛:;()\[\]{}*_~`\-]+")


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    text = text.replace("ي", "ی").replace("ك", "ک")  # Arabic vs Persian letter forms
    return " ".join(t for t in _DROP.split(text) if t)


def is_notetaker(name: str, aliases: list[str]) -> bool:
    """True when a roster name is another meeting bot, not a person.

    Matched case-insensitively as a substring, so "Fireflies.ai Notetaker Saina"
    is caught by "fireflies". Used to decide whether the bot is really alone:
    a room whose only other occupants are notetakers holds no attendee.
    """
    folded = name.casefold()
    return any(a.casefold() in folded for a in aliases if a.strip())


def human_others(others: tuple[str, ...], aliases: list[str]) -> tuple[str, ...]:
    return tuple(n for n in others if not is_notetaker(n, aliases))


def is_allow(text: str, words: list[str]) -> bool:
    message = normalise(text)
    return bool(message) and message in {normalise(w) for w in words}


def is_stop(text: str, words: list[str]) -> bool:
    message = normalise(text)
    padded = f" {message} "
    for word in words:
        w = normalise(word)
        if not w:
            continue
        if len(w) <= 2:
            if message == w:
                return True
        elif f" {w} " in padded:
            return True
    return False


# -------------------------------------------------------------------- machine
@dataclass
class ConsentMachine:
    policy: MeetingsPolicy
    started_at: float  # monotonic seconds
    # Hard cap on recording length for this meeting (minutes); None falls back
    # to policy.limits.max_meeting_minutes. The caller sets it from the meeting's
    # scheduled length plus overrun_grace so a standing room is left in good time.
    max_minutes: float | None = None
    state: State = State.JOINING
    consent_method: str | None = None  # admitted | chat_allow
    consent_by: str | None = None
    consent_at: float | None = None
    stopped_by: str | None = None
    stop_reason: str | None = None
    keep_audio: bool = False
    _lobby_since: float | None = None
    _request_at: float | None = None
    _recording_since: float | None = None
    _alone_since: float | None = None
    log: list[str] = field(default_factory=list)

    @property
    def done(self) -> bool:
        return self.state in END_STATES

    # -- helpers
    def _end(self, state: State, reason: str, *, recording: bool) -> list[Action]:
        actions: list[Action] = []
        if recording:
            keep = state == State.CAPTURED or self.policy.consent.on_stop == "keep_until_stop"
            self.keep_audio = keep
            actions.append(StopRecording(keep=keep))
        self.state = state
        self.stop_reason = reason
        self.log.append(f"{state}: {reason}")
        actions.append(Leave(reason))
        return actions

    def _start(self, now: float, method: str, by: str) -> list[Action]:
        self.state = State.RECORDING
        self.consent_method, self.consent_by, self.consent_at = method, by, now
        self._recording_since = now
        self.log.append(f"recording: consent {method} by {by}")
        return [StartRecording(), PostNotice("recording")]

    # -- main entry
    def handle(self, event: Event, now: float) -> list[Action]:
        if self.done:
            return []
        limits, consent = self.policy.limits, self.policy.consent
        state = self.state

        if isinstance(event, InLobby) and state == State.JOINING:
            self.state, self._lobby_since = State.WAITING_IN_LOBBY, now
            return []

        if isinstance(event, Denied) and state in (State.JOINING, State.WAITING_IN_LOBBY):
            return self._end(State.NOT_ADMITTED, "denied by the host", recording=False)

        if isinstance(event, Admitted) and state in (State.JOINING, State.WAITING_IN_LOBBY):
            if not event.automatically:
                return self._start(now, "admitted", "the host")
            if not consent.require_chat_allow_if_auto_admitted:
                return self._start(now, "joined", "")
            self.state, self._request_at = State.AWAITING_CONSENT, now
            return [PostNotice("consent_request")]

        if isinstance(event, Chat) and not event.from_bot:
            if state == State.AWAITING_CONSENT:
                if is_stop(event.text, consent.stop_words):
                    self.stopped_by = event.author
                    return self._end(
                        State.CONSENT_DECLINED, f"declined by {event.author}", recording=False
                    )
                if is_allow(event.text, consent.allow_words):
                    return self._start(now, "chat_allow", event.author)
            elif state == State.RECORDING and is_stop(event.text, consent.stop_words):
                self.stopped_by = event.author
                actions = [PostNotice("stopped")]
                return actions + self._end(
                    State.STOPPED_BY_ATTENDEE, f"stopped by {event.author}", recording=True
                )
            return []

        if isinstance(event, Roster):
            # Other notetakers/AI agents are not attendees: the bot is "alone"
            # unless a real person is present, so it won't record a bot-only room.
            if human_others(event.others, self.policy.notetaker_aliases):
                self._alone_since = None
            elif self._alone_since is None:
                self._alone_since = now
            if event.joined and consent.renotice_on_join:
                if state == State.RECORDING:
                    return [PostNotice("recording")]
                if state == State.AWAITING_CONSENT:
                    return [PostNotice("consent_request")]
            return []

        if isinstance(event, Removed):
            if state == State.RECORDING:
                self.stopped_by = "the host (removed the notetaker)"
                return self._end(
                    State.STOPPED_BY_ATTENDEE, "removed from the meeting", recording=True
                )
            if state == State.AWAITING_CONSENT:
                return self._end(State.CONSENT_DECLINED, "removed before consent", recording=False)
            return self._end(State.NOT_ADMITTED, "removed before admission", recording=False)

        if isinstance(event, MeetingEnded):
            if state == State.RECORDING:
                return self._end(State.CAPTURED, "meeting ended", recording=True)
            if state == State.AWAITING_CONSENT:
                return self._end(State.CONSENT_DECLINED, "ended before consent", recording=False)
            return self._end(State.NOT_ADMITTED, "ended before admission", recording=False)

        if isinstance(event, Tick):
            return self._tick(now, limits, consent)
        return []

    def _tick(self, now: float, limits, consent) -> list[Action]:
        state = self.state
        if state in (State.JOINING, State.WAITING_IN_LOBBY):
            since = self._lobby_since if self._lobby_since is not None else self.started_at
            if now - since >= limits.lobby_timeout_minutes * 60:
                return self._end(State.NOT_ADMITTED, "not admitted in time", recording=False)
        elif state == State.AWAITING_CONSENT:
            if (
                now - (now if self._request_at is None else self._request_at)
                >= consent.consent_wait_minutes * 60
            ):
                return self._end(State.CONSENT_DECLINED, "nobody allowed in time", recording=False)
            if (
                self._alone_since is not None
                and now - self._alone_since >= limits.alone_timeout_minutes * 60
            ):
                return self._end(State.CONSENT_DECLINED, "everyone left", recording=False)
        elif state == State.RECORDING:
            if (
                self._alone_since is not None
                and now - self._alone_since >= limits.alone_timeout_minutes * 60
            ):
                return self._end(State.CAPTURED, "alone in the meeting", recording=True)
            cap = limits.max_meeting_minutes if self.max_minutes is None else self.max_minutes
            if (
                now - (now if self._recording_since is None else self._recording_since)
                >= cap * 60
            ):
                return self._end(State.CAPTURED, "maximum length reached", recording=True)
        return []
