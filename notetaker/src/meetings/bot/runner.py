"""One bot in one call: adapter + consent machine + capture + timeline.

The loop samples the page every ``sample_ms`` (250 ms): admission while in the
lobby; then ended/removed, chat, roster and the active speaker. Each
observation becomes an event for :class:`ConsentMachine`, and its actions are
carried out here: post a notice, start or stop recording, leave.

Nothing is recorded before ``StartRecording``. On any error while recording
the audio captured so far is kept (consent for it was given) and the outcome
is ``interrupted``; on an error before recording nothing exists to keep.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from common.timeutil import utcnow
from meetings import __version__
from meetings.bot.adapters.base import BotSignedOut, MeetingAdapter
from meetings.bot.capture import AudioCapture
from meetings.bot.consent import (
    END_STATES,
    Admitted,
    Chat,
    ConsentMachine,
    Denied,
    InLobby,
    Leave,
    MeetingEnded,
    PostNotice,
    Removed,
    Roster,
    StartRecording,
    State,
    StopRecording,
    Tick,
)
from meetings.bot.streams import StreamRecorder
from meetings.bot.timeline import TimelineRecorder
from meetings.config import MeetingsPolicy

logger = logging.getLogger(__name__)

MAX_CONSECUTIVE_ERRORS = 20  # ~5 s of a broken page at 250 ms
POLL_STEP_TIMEOUT_S = 10.0  # a single live-page read may not hang the bot longer


@dataclass
class BotResult:
    url: str
    platform: str
    outcome: str  # a consent end state, or "interrupted" / "failed"
    reason: str
    consent_method: str | None = None
    consent_by: str | None = None
    consent_at: datetime | None = None
    stopped_by: str | None = None
    started_at: datetime | None = None  # UTC, when recording began
    ended_at: datetime | None = None
    audio_path: Path | None = None  # None unless audio is kept
    streams_dir: Path | None = None  # per-stream recordings, when kept
    duration_ms: int = 0
    spans: list[dict] = field(default_factory=list)
    roster: list[dict] = field(default_factory=list)
    notices: int = 0
    log: list[str] = field(default_factory=list)

    def sidecar(self) -> dict:
        data = asdict(self)
        data["audio_path"] = str(self.audio_path) if self.audio_path else None
        data["streams_dir"] = str(self.streams_dir) if self.streams_dir else None
        for key in ("consent_at", "started_at", "ended_at"):
            data[key] = data[key].isoformat() if data[key] else None
        data["bot_version"] = __version__
        return data


def notice_text(policy: MeetingsPolicy, kind: str) -> str:
    source = {
        "consent_request": policy.consent_message,
        "recording": policy.recording_message,
        "stopped": policy.stopped_message,
    }[kind]
    order = [lang for lang in ("en", "fa", "ar") if lang in source] + [
        lang for lang in source if lang not in ("en", "fa", "ar")
    ]
    return "\n".join(source[lang] for lang in order)


async def run_bot(
    page,
    adapter: MeetingAdapter,
    capture: AudioCapture,
    policy: MeetingsPolicy,
    *,
    url: str,
    out_dir: Path,
    sample_ms: int = 250,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    streams: StreamRecorder | None = None,
    max_minutes: float | None = None,
    on_state: Callable[[str], None] | None = None,
) -> BotResult:
    out_dir.mkdir(parents=True, exist_ok=True)
    machine = ConsentMachine(policy, started_at=clock(), max_minutes=max_minutes)
    timeline = TimelineRecorder()
    result = BotResult(url=url, platform=adapter.platform, outcome="failed", reason="")
    t0: float | None = None  # monotonic time audio started
    seen: set[str] | None = None  # chat ids already handled
    # Diagnostics for adapting selectors to a platform's real page: page
    # snapshots (on the first chat read, then 20 s and 60 s in) written to the
    # directory MEETINGS_BOT_DUMP_DOM names, and every chat message read is
    # logged. Off unless enabled; holds names and chat text: test meetings only.
    dump_env = os.environ.get("MEETINGS_BOT_DUMP_DOM", "")
    dump_dir = Path(dump_env) if dump_env else None
    dom_dumps = [0, 20, 60] if dump_dir else []
    started_s = clock()

    async def snapshot() -> None:
        if dom_dumps and clock() - started_s >= dom_dumps[0]:
            dump_dir.mkdir(parents=True, exist_ok=True)
            path = dump_dir / f"dom-{int(clock() - started_s)}s.html"
            dom_dumps.pop(0)
            path.write_text(await page.content(), encoding="utf-8")

    # A single Playwright call that hangs on the live meeting page (a roster or
    # chat read, a snapshot) must not freeze the whole bot: time each poll step
    # out so it is logged, counted as an error and retried, and the bot leaves
    # cleanly after MAX_CONSECUTIVE_ERRORS instead of sitting frozen until the
    # platform drops it.
    async def timed(name, coro):
        try:
            return await asyncio.wait_for(coro, POLL_STEP_TIMEOUT_S)
        except TimeoutError:
            logger.warning("poll step %r exceeded %ss on the live page", name, POLL_STEP_TIMEOUT_S)
            raise

    known: set[str] = set()  # roster names already seen
    recording = False
    errors = 0
    last_state = machine.state

    def note_state() -> None:
        """Report a consent-machine state change so the caller can persist it.

        Without this the stored status is only written when the bot leaves, so a
        meeting shows "joining" for its whole life and then jumps to its end
        state. End states are left to the caller's store step; this reports the
        live ones (waiting_in_lobby, awaiting_consent, recording).
        """
        nonlocal last_state
        if machine.state == last_state:
            return
        last_state = machine.state
        if on_state is not None and machine.state not in END_STATES:
            try:
                on_state(str(machine.state))
            except Exception:  # a status write must never take the bot down
                logger.warning("could not persist live status %s", machine.state, exc_info=True)

    def rel_ms() -> int:
        return int((clock() - t0) * 1000) if t0 is not None else 0

    async def act(actions) -> bool:
        """Carry out actions; True once the bot should leave."""
        nonlocal t0, recording
        leave = False
        for action in actions:
            logger.debug("action: %s", type(action).__name__)
            if isinstance(action, PostNotice):
                text = notice_text(policy, action.kind)
                if not text.strip():
                    continue  # notice disabled in policy: post nothing at all
                try:
                    await adapter.post_chat(page, text)
                    result.notices += 1
                except Exception as exc:  # never block a stop/leave on chat
                    logger.warning("could not post %s notice: %s", action.kind, exc)
            elif isinstance(action, StartRecording):
                t0 = await asyncio.to_thread(capture.start, out_dir / "capture.flac")
                recording = True
                if streams is not None:
                    await streams.start(page, t0)
                result.started_at = utcnow()
            elif isinstance(action, StopRecording):
                result.duration_ms = rel_ms()
                timeline.finish(result.duration_ms)
                await asyncio.to_thread(capture.stop)
                recording = False
                if streams is not None:
                    result.streams_dir = await streams.stop(page, keep=action.keep)
                if action.keep:
                    result.audio_path = capture.path
                elif capture.path and capture.path.exists():
                    capture.path.unlink()  # on_stop: discard
            elif isinstance(action, Leave):
                leave = True
        return leave

    try:
        if streams is not None:
            await streams.attach(page)  # before the meeting page loads
        status = await adapter.open(page, url, policy.bot_display_name)
        if status == "lobby":
            machine.handle(InLobby(), clock())
            leaving = False
        elif status == "denied":
            leaving = await act(machine.handle(Denied(), clock()))
        else:
            leaving = await act(machine.handle(Admitted(automatically=True), clock()))
        note_state()

        while not leaving:
            await sleep(sample_ms / 1000)
            now = clock()
            events = []
            try:
                if machine.state == State.WAITING_IN_LOBBY:
                    admission = await timed("admission", adapter.admission(page))
                    if admission == "in_call":
                        events.append(Admitted(automatically=False))
                    elif admission == "denied":
                        events.append(Denied())
                else:
                    ended = await timed("has_ended", adapter.has_ended(page))
                    if ended == "removed":
                        events.append(Removed())
                    elif ended == "ended":
                        events.append(MeetingEnded())
                    else:
                        await timed("keep_devices_off", adapter.keep_devices_off(page))
                        messages = await timed("chat", adapter.chat_messages(page))
                        if dump_dir:
                            await timed("snapshot", snapshot())
                            for m in messages:
                                if seen is None or m.id not in seen:
                                    logger.info(
                                        "chat read: id=%s author=%r bot=%s new=%s text=%r",
                                        m.id, m.author, m.from_bot, seen is not None, m.text[:120],
                                    )  # fmt: skip
                        if seen is None:  # history from before we joined never counts
                            seen = {m.id for m in messages}
                        for m in messages:
                            if m.id not in seen:
                                seen.add(m.id)
                                events.append(Chat(m.author, m.text, from_bot=m.from_bot))
                        names = set(await timed("roster", adapter.roster(page)))
                        joined = tuple(sorted(names - known)) if known else ()
                        known |= names
                        events.append(Roster(tuple(sorted(names)), joined))
                        logger.debug("roster: %r", sorted(names))
                        if recording:
                            timeline.sample_roster(rel_ms(), names)
                            spoke = set(await timed("speakers", adapter.active_speakers(page)))
                            timeline.sample_speakers(rel_ms(), spoke)
                errors = 0
            except BotSignedOut:
                raise
            except Exception as exc:
                errors += 1
                logger.debug("sample failed (%d): %s", errors, exc)
                if errors >= MAX_CONSECUTIVE_ERRORS:
                    raise
            events.append(Tick())
            for event in events:
                if await act(machine.handle(event, now)):
                    leaving = True
                    note_state()
                    break
                note_state()

        result.outcome, result.reason = str(machine.state), machine.stop_reason or ""
    except Exception as exc:
        logger.exception("bot failed in %s", url)
        if recording:
            result.duration_ms = rel_ms()
            timeline.finish(result.duration_ms)
            await asyncio.to_thread(capture.stop)
            result.audio_path = capture.path
            result.outcome = "interrupted"
            if streams is not None:
                result.streams_dir = await streams.stop(page, keep=True)
        else:
            result.outcome = "failed"
        result.reason = f"{type(exc).__name__}: {exc}"
        if isinstance(exc, BotSignedOut):
            result.outcome = "failed"
    finally:
        try:
            await adapter.leave(page)
        except Exception:
            pass

    result.consent_method, result.consent_by = machine.consent_method, machine.consent_by
    if machine.consent_at is not None:
        result.consent_at = utcnow() if result.started_at is None else result.started_at
    result.stopped_by = machine.stopped_by
    result.ended_at = utcnow()
    result.spans = [asdict(s) for s in timeline.spans]
    result.roster = [asdict(p) for p in timeline.presence.values()]
    result.log = machine.log
    (out_dir / "capture.json").write_text(
        json.dumps(result.sidecar(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result
