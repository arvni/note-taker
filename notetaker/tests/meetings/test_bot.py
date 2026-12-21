"""Bot: timeline, Meet adapter and runner against a fake Meet page (M7).

The fake page (fake_pages/meet.html) mimics the DOM states the adapter relies
on. These tests prove the bot's logic, not that the selectors match today's
Meet; that is the manual acceptance step.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from meetings.bot.adapters import adapter_for
from meetings.bot.adapters.meet import MeetAdapter
from meetings.bot.runner import notice_text, run_bot
from meetings.bot.timeline import TimelineRecorder
from meetings.config import MeetingsPolicy

FAKE = (Path(__file__).parent / "fake_pages" / "meet.html").as_uri()


# ------------------------------------------------------------------ timeline
def test_timeline_spans_bridge_flicker_and_roster():
    tl = TimelineRecorder(bridge_ms=500)
    tl.sample_roster(0, {"Sara"})
    for t, who in [
        (0, {"Sara"}),
        (250, {"Sara"}),
        (500, set()),
        (750, {"Sara"}),
        (1000, {"Ali", "Sara"}),
        (2000, {"Ali"}),
        (3000, set()),
        (5000, {"Sara"}),
    ]:
        tl.sample_speakers(t, who)
    tl.sample_roster(1000, {"Sara", "Ali"})
    tl.sample_roster(4000, {"Sara"})
    tl.finish(6000)
    spans = sorted((s.name, s.start_ms, s.end_ms) for s in tl.spans)
    assert spans == [("Ali", 1000, 3000), ("Sara", 0, 2000), ("Sara", 5000, 6000)]
    assert (tl.presence["Ali"].joined_ms, tl.presence["Ali"].left_ms) == (1000, 4000)
    assert tl.presence["Sara"].left_ms == 6000


def test_adapter_routing():
    assert isinstance(adapter_for("https://meet.google.com/abc-defg-hij"), MeetAdapter)
    for url in [
        "https://meet.google.com.evil.example/abc-defg-hij",
        "http://meet.google.com/abc-defg-hij",
        "https://meet.google.com/landing",
    ]:
        with pytest.raises(ValueError):
            adapter_for(url)


def test_notices_order_languages_and_empty_is_blank():
    # When set, a notice renders its languages in en, fa, ar order.
    policy = MeetingsPolicy(
        consent_message={"fa": "ب", "en": "a", "ar": "ج"},
        recording_message={"en": "recording"},
    )
    assert notice_text(policy, "consent_request") == "a\nب\nج"
    assert notice_text(policy, "recording") == "recording"
    # An empty notice (disabled in policy) renders to nothing: the bot posts no message.
    assert notice_text(MeetingsPolicy(recording_message={}), "recording") == ""


# ------------------------------------------------------------- with browser
class FakeCapture:
    def __init__(self, clock):
        self.clock, self.path, self.started, self.stopped = clock, None, 0, 0

    def start(self, path):
        self.path, self.started = path, self.started + 1
        path.write_bytes(b"fLaC" + b"\0" * 64)
        return self.clock()

    def stop(self):
        self.stopped += 1


class Script:
    """A fake clock; at given fake seconds it runs JS on the page."""

    def __init__(self, page, steps):
        self.page, self.now = page, 0.0
        self.steps = sorted(steps, key=lambda s: s[0])

    def clock(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds
        while self.steps and self.steps[0][0] <= self.now:
            await self.page.evaluate(self.steps.pop(0)[1])
        await asyncio.sleep(0)


def browser_run(coro_fn):
    from playwright.async_api import async_playwright

    async def main():
        async with async_playwright() as p:
            try:
                browser = await p.chromium.launch()
            except Exception as exc:  # pragma: no cover
                pytest.skip(f"no Chromium for Playwright: {exc}")
            page = await browser.new_page()
            try:
                return await coro_fn(page)
            finally:
                await browser.close()

    return asyncio.run(main())


def fast_policy(strict: bool = False) -> MeetingsPolicy:
    """Real rules, short clocks: lobby 30 s, consent 20 s, alone 10 s.

    strict: the optional mode where auto-admission needs an "allow" in chat.
    """
    policy = MeetingsPolicy(consent_message={"en": "Reply allow to start."})
    policy.consent.require_chat_allow_if_auto_admitted = strict
    policy.limits.lobby_timeout_minutes = 0.5
    policy.limits.alone_timeout_minutes = 10 / 60
    policy.consent.consent_wait_minutes = 20 / 60
    return policy


def run_scenario(tmp_path, mode, steps, policy=None, streams=None):
    policy = policy or fast_policy()

    async def scenario(page):
        script = Script(page, steps)
        capture = FakeCapture(script.clock)
        result = await run_bot(
            page,
            MeetAdapter(),
            capture,
            policy,
            url=f"{FAKE}?mode={mode}",
            out_dir=tmp_path / "bot",
            clock=script.clock,
            sleep=script.sleep,
            streams=streams,
        )
        state = await page.evaluate(
            "({sent: window.sentByBot, mic: !!window.micOff, cam: !!window.camOff})"
        )
        return result, capture, state

    return browser_run(scenario)


def test_admitted_by_host_records_timeline_until_meeting_ends(tmp_path):
    result, capture, page = run_scenario(
        tmp_path,
        "lobby",
        [
            (2, "fake.admit(); fake.join('Sara'); fake.join('Ali')"),
            (3, "fake.speaking(['Sara'])"),
            (6, "fake.speaking(['Ali'])"),
            (8, "fake.speaking([]); fake.join('Mo')"),
            (10, "fake.end()"),
        ],
    )
    assert result.outcome == "captured" and result.reason == "meeting ended"
    assert (result.consent_method, result.consent_by) == ("admitted", "the host")
    assert page["mic"] and page["cam"]  # joined with mic and camera off
    assert capture.started == 1 and capture.stopped == 1
    assert result.audio_path is not None and result.audio_path.exists()
    spans = {(s["name"], s["start_ms"], s["end_ms"]) for s in result.spans}
    # admitted at 2.0 s → audio t0; Sara highlighted 3.0–6.0 s, Ali 6.0–8.0 s
    assert spans == {("Sara", 1000, 4000), ("Ali", 4000, 6000)}
    assert {p["name"] for p in result.roster} == {"Sara", "Ali", "Mo"}
    # recording notice at start, again when Mo joined
    assert len(page["sent"]) == 2 and "recording" in page["sent"][0]
    sidecar = json.loads((tmp_path / "bot" / "capture.json").read_text())
    assert sidecar["outcome"] == "captured" and sidecar["platform"] == "google_meet"


def test_denied_records_nothing(tmp_path):
    result, capture, page = run_scenario(tmp_path, "lobby", [(5, "fake.deny()")])
    assert result.outcome == "not_admitted" and capture.started == 0
    assert result.audio_path is None and page["sent"] == []


def test_lobby_timeout(tmp_path):
    result, capture, _ = run_scenario(tmp_path, "lobby", [])
    assert result.outcome == "not_admitted" and result.reason == "not admitted in time"
    assert capture.started == 0


def test_auto_admitted_waits_for_allow(tmp_path):
    result, capture, page = run_scenario(
        tmp_path,
        "auto",
        [
            (0.5, "fake.join('Sara'); fake.say('Sara', 'allow')"),
            (3, "fake.say('Ali', 'allow')"),
            (6, "fake.say('Ali', 'stop recording')"),
        ],
        fast_policy(strict=True),
    )
    assert page["sent"][0] == "Reply allow to start."
    assert result.consent_method == "chat_allow"
    assert result.outcome == "stopped_by_attendee" and result.stopped_by == "Ali"
    assert result.audio_path == tmp_path / "bot" / "capture.flac"  # kept up to the stop
    assert "Recording stopped" in page["sent"][-1]


def test_chat_history_from_before_joining_is_ignored(tmp_path):
    async def scenario(page):
        script = Script(page, [(1, "fake.join('Sara')")])
        await page.goto(f"{FAKE}?mode=auto")
        await page.evaluate("fake.say('Sara', 'allow')")  # already in the chat
        page.goto = _no_reload(page.goto)
        return await run_bot(
            page,
            MeetAdapter(),
            FakeCapture(script.clock),
            fast_policy(strict=True),
            url=f"{FAKE}?mode=auto",
            out_dir=tmp_path / "bot",
            clock=script.clock,
            sleep=script.sleep,
        )

    result = browser_run(scenario)
    assert result.outcome == "consent_declined" and result.reason == "nobody allowed in time"


def _no_reload(goto):
    async def keep(url, **kwargs):
        return None  # keep the page (and its chat history) as it is

    return keep


def test_auto_admitted_nobody_allows(tmp_path):
    result, capture, _ = run_scenario(
        tmp_path, "auto", [(1, "fake.join('Sara')")], fast_policy(strict=True)
    )
    assert result.outcome == "consent_declined" and capture.started == 0


def test_auto_admitted_records_at_once_by_default(tmp_path):
    """Decision 2026-11-21: being in the meeting is enough; no "reply allow"."""
    result, capture, page = run_scenario(
        tmp_path, "auto", [(1, "fake.join('Sara')"), (4, "fake.say('Sara', 'stop recording')")]
    )
    assert result.consent_method == "joined" and capture.started == 1
    assert "allow" not in page["sent"][0].lower() and "recording" in page["sent"][0]
    assert result.outcome == "stopped_by_attendee"


def test_removed_while_recording(tmp_path):
    result, _, _ = run_scenario(
        tmp_path, "lobby", [(1, "fake.admit(); fake.join('Sara')"), (4, "fake.remove()")]
    )
    assert result.outcome == "stopped_by_attendee" and result.audio_path is not None


def test_stop_with_discard_policy_deletes_audio(tmp_path):
    policy = fast_policy()
    policy.consent.on_stop = "discard"
    result, _, _ = run_scenario(
        tmp_path,
        "lobby",
        [(1, "fake.admit(); fake.join('Sara')"), (4, "fake.say('Sara', 'stop recording')")],
        policy,
    )
    assert result.outcome == "stopped_by_attendee" and result.audio_path is None
    assert not (tmp_path / "bot" / "capture.flac").exists()


def test_alone_leaves_and_keeps(tmp_path):
    result, _, _ = run_scenario(
        tmp_path,
        "lobby",
        [
            (1, "fake.admit(); fake.join('Sara')"),
            (5, "fake.leaveCall('Sara')"),
        ],
    )
    assert result.outcome == "captured" and result.reason == "alone in the meeting"
    assert result.audio_path is not None


def test_signed_out_profile_fails_loudly(tmp_path):
    result, capture, _ = run_scenario(tmp_path, "signed_out", [])
    assert result.outcome == "failed" and "signed out" in result.reason
    assert capture.started == 0


def test_page_breaking_mid_recording_keeps_what_was_consented(tmp_path):
    result, capture, _ = run_scenario(
        tmp_path,
        "lobby",
        [
            (1, "fake.admit(); fake.join('Sara')"),
            (3, "document.body.innerHTML = ''; window.fake = null"),
        ],
    )
    # tiles/chat vanish: roster empty → alone → leave after 2 min, keeping audio
    assert result.outcome == "captured" and result.audio_path is not None


def test_on_state_reports_live_transitions(tmp_path):
    # The caller learns the live state as it changes, so the stored status is not
    # stuck at "joining" for the whole call. End states are left to the store step.
    seen: list[str] = []

    async def scenario(page):
        script = Script(page, [(2, "fake.admit(); fake.join('Sara')"), (6, "fake.end()")])
        return await run_bot(
            page,
            MeetAdapter(),
            FakeCapture(script.clock),
            fast_policy(),
            url=f"{FAKE}?mode=lobby",
            out_dir=tmp_path / "bot",
            clock=script.clock,
            sleep=script.sleep,
            on_state=seen.append,
        )

    result = browser_run(scenario)
    assert result.outcome == "captured"
    assert seen == ["waiting_in_lobby", "recording"]


# ------------------------------------------------- store + pipeline (service)
from contextlib import asynccontextmanager  # noqa: E402

from sqlalchemy import select  # noqa: E402

from meetings.audio import ffmpeg as _ffmpeg  # noqa: E402
from meetings.bot.runner import BotResult  # noqa: E402
from meetings.bot.service import attend, create_meeting, store_result  # noqa: E402
from meetings.media import MediaStore  # noqa: E402
from meetings.models import Capture, Delivery, Participant, Segment  # noqa: E402
from meetings.models import SpeakerTimelineEntry as TimelineRow  # noqa: E402
from meetings.pipeline import Pipeline  # noqa: E402
from tests.meetings.conftest import FakeMailer  # noqa: E402
from tests.meetings.test_pipeline import FakeTranscriber  # noqa: E402


def test_create_meeting_routes_and_flags_sensitive(msession, mpolicy):
    m = create_meeting(
        msession, "https://meet.google.com/abc-defg-hij", mpolicy, title="Patient case review"
    )
    assert (m.platform, m.status, m.sensitive) == ("google_meet", "joining", True)


def test_nothing_is_kept_without_consent(msession, mpolicy, msettings):
    media = MediaStore(msettings.media_dir)
    m = create_meeting(msession, "https://meet.google.com/abc-defg-hij", mpolicy)
    bot_dir = media.meeting_dir(m.uid) / "bot"
    bot_dir.mkdir()
    (bot_dir / "capture.json").write_text("{}")
    result = BotResult(
        url=m.url,
        platform="google_meet",
        outcome="consent_declined",
        reason="nobody allowed in time",
        roster=[{"name": "Sara", "joined_ms": 0, "left_ms": 9}],
    )
    assert store_result(msession, m, result, media=media, policy=mpolicy) is False
    assert m.status == "consent_declined" and m.status_detail == "nobody allowed in time"
    assert m.consent_method is None
    assert msession.scalar(select(Participant)) is None and msession.scalar(select(Capture)) is None
    assert not bot_dir.exists()


def test_outcome_notice_to_organiser(msession, mpolicy, msettings, tmp_path):
    m = create_meeting(
        msession,
        "https://meet.google.com/abc-defg-hij",
        mpolicy,
        title="Ops",
        organiser_email="sara@lab.test",
    )
    mailer = FakeMailer()

    @asynccontextmanager
    async def launch():
        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.launch()
            page = await browser.new_page()
            await page.goto(f"{FAKE}?mode=lobby")
            await page.evaluate("fake.deny()")
            page.goto = _no_reload(page.goto)
            yield page
            await browser.close()

    m.url = "https://meet.google.com/abc-defg-hij"
    result = asyncio.run(
        attend(
            msession,
            m,
            settings=msettings,
            policy=mpolicy,
            launch=launch,
            capture=FakeCapture(lambda: 0.0),
            mailer_factory=lambda: mailer,
        )
    )
    assert result.outcome == "not_admitted" and m.status == "not_admitted"
    assert [x["Subject"] for x in mailer.sent] == ["Notetaker: no notes for Ops"]
    assert msession.scalar(select(Delivery)).kind == "outcome"


def test_attend_persists_live_status_and_caps_by_schedule(msession, mpolicy, msettings):
    # Fix A: the bot's live status is written to the meeting as it happens, so the
    # UI shows "recording" during the call, not "joining" until the end.
    # Fix B: recording is capped at the scheduled length + overrun grace.
    import datetime as _dt

    import meetings.bot.service as service

    m = create_meeting(msession, "https://meet.google.com/abc-defg-hij", mpolicy, title="Ops")
    m.scheduled_start = _dt.datetime(2026, 1, 1, 10, 0)
    m.scheduled_end = _dt.datetime(2026, 1, 1, 10, 30)  # a 30-minute meeting
    msession.commit()
    mpolicy.limits.overrun_grace_minutes = 20

    captured: dict = {}

    async def fake_run_bot(page, adapter, capture, policy, *, on_state, max_minutes, **kw):
        captured["max_minutes"] = max_minutes
        on_state("waiting_in_lobby")
        on_state("recording")  # the caller should persist this and set actual_start
        captured["status_during_call"] = m.status
        captured["actual_start_set"] = m.actual_start is not None
        return BotResult(url=m.url, platform="google_meet", outcome="not_admitted", reason="")

    @asynccontextmanager
    async def launch():
        yield object()  # the page is never touched by the fake

    real_run = service.run_bot
    service.run_bot = fake_run_bot
    try:
        asyncio.run(
            attend(
                msession, m, settings=msettings, policy=mpolicy,
                launch=launch, capture=FakeCapture(lambda: 0.0),
                mailer_factory=lambda: FakeMailer(),
            )
        )
    finally:
        service.run_bot = real_run

    assert captured["max_minutes"] == 30 + 20  # scheduled length + grace, under the 240 cap
    assert captured["status_during_call"] == "recording"  # written live, mid-call
    assert captured["actual_start_set"] is True


@pytest.mark.skipif(not _ffmpeg.available(), reason="ffmpeg not installed")
def test_meeting_to_named_transcript(msession, mpolicy, msettings, notes_backend, tmp_path):
    """Fake Meet → bot → stored timeline → pipeline → the speaker is named Sara."""
    import subprocess

    audio = tmp_path / "tone.flac"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=f=300:d=16",
            "-c:a",
            "flac",
            str(audio),
        ],
        check=True,
    )

    class ToneCapture(FakeCapture):
        def start(self, path):
            path.write_bytes(audio.read_bytes())
            self.path = path
            return self.clock()

    m = create_meeting(msession, "https://meet.google.com/abc-defg-hij", mpolicy, title="Ops")

    @asynccontextmanager
    async def launch():
        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.launch()
            page = await browser.new_page()
            await page.goto(f"{FAKE}?mode=lobby")
            script = Script(
                page,
                [
                    (1, "fake.admit(); fake.join('Sara'); fake.join('Ali')"),
                    (11.4, "fake.speaking(['Sara'])"),  # words are at 10.0–10.9 s of audio
                    (12.6, "fake.speaking([])"),
                    (16, "fake.end()"),
                ],
            )
            page.goto = _no_reload(page.goto)
            launch.script = script
            yield page
            await browser.close()

    import meetings.bot.service as service

    real_run = service.run_bot

    async def run_with_fake_clock(page, adapter, capture, policy, **kw):
        s = launch.script
        capture.clock = s.clock
        return await real_run(page, adapter, capture, policy, clock=s.clock, sleep=s.sleep, **kw)

    service.run_bot = run_with_fake_clock
    try:
        pipeline = Pipeline(
            msession,
            msettings,
            mpolicy,
            transcriber_factory=lambda _n: FakeTranscriber(),
            notes_backend=notes_backend,
            mailer_factory=lambda: FakeMailer(),
        )
        result = asyncio.run(
            attend(
                msession,
                m,
                settings=msettings,
                policy=mpolicy,
                launch=launch,
                capture=ToneCapture(lambda: 0.0),
                process=pipeline.process,
            )
        )
    finally:
        service.run_bot = real_run

    assert result.outcome == "captured"
    assert m.consent_method == "admitted" and m.status == "ready"
    rows = list(msession.scalars(select(TimelineRow)))
    assert [(r.start_ms, r.end_ms) for r in rows] == [(10_500, 11_750)]
    seg = msession.scalar(select(Segment).where(Segment.is_gap.is_(False)))
    assert seg.speaker.display_name == "Sara" and seg.speaker.method == "platform"
    names = {p.display_name: p.is_bot for p in msession.scalars(select(Participant))}
    assert names == {"Lab Notetaker (recording)": True, "Sara": False, "Ali": False}
    sidecar = msession.scalar(select(Capture)).sidecar
    assert sidecar["outcome"] == "captured" and sidecar["consent_method"] == "admitted"


def test_login_window_is_a_plain_browser_on_the_bot_profile(tmp_path):
    from meetings.bot.browser import login_command

    cmd = login_command("/opt/chromium", tmp_path / "default", "https://accounts.google.com/")
    assert cmd[0] == "/opt/chromium" and cmd[-1] == "https://accounts.google.com/"
    assert f"--user-data-dir={tmp_path / 'default'}" in cmd
    assert not any("automation" in arg or "remote-debugging" in arg for arg in cmd)


def test_waiting_room_with_leave_button_is_not_admission():
    """Real Meet (2026-11-21): the waiting room shows "Leave call" too. Seeing it
    must not count as being let in, or recording would start in the lobby."""
    from meetings.bot.adapters.meet import MeetAdapter

    async def main():
        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.launch()
            page = await browser.new_page()
            await page.goto(f"{FAKE}?mode=lobby")
            adapter = MeetAdapter()
            await page.evaluate("fake.state('lobby')")
            assert await page.locator('[aria-label="Leave call"]').first.is_visible()
            waiting = await adapter.admission(page)
            await page.evaluate("fake.admit()")
            admitted = await adapter.admission(page)
            await browser.close()
            return waiting, admitted

    assert asyncio.run(main()) == ("lobby", "in_call")


def test_stale_chromium_lock_is_cleared(tmp_path):
    from meetings.bot.browser import clear_stale_locks

    (tmp_path / "SingletonLock").symlink_to("dead-host-123")  # dangling, as Chromium leaves it
    (tmp_path / "SingletonCookie").write_text("x")
    (tmp_path / "Cookies").write_text("keep")
    clear_stale_locks(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["Cookies"]


def test_bot_ignores_its_own_notice_whoever_meet_says_sent_it():
    """First real call: the notice ("type 'stop recording'") came back with no
    sender name and stopped the recording. Own text is recognised by content."""
    from meetings.bot.adapters.meet import MeetAdapter

    adapter = MeetAdapter()
    notice = "Lab Notetaker is recording. Type 'stop recording' to stop.\nبرای توقف «توقف» بنویسید."

    class Page:
        async def evaluate(self, *_):
            return [
                {"id": "1", "author": "", "text": notice},
                # one line of it on its own, spacing changed
                {"id": "2", "author": "", "text": "برای  توقف «توقف» بنویسید."},
                {"id": "3", "author": "Sara", "text": "stop recording"},
            ]

    async def no_chat(page):
        return None

    adapter._open_chat = no_chat
    adapter.remember_posted(notice)
    mine = [m.from_bot for m in asyncio.run(adapter.chat_messages(Page()))]
    assert mine == [True, True, False]


def test_chat_read_like_real_meet_pending_copy_and_pin_icon():
    """Real Meet: own message shows pending (temp id), then a saved copy; every
    message carries a pin button whose icon text is "keep"."""
    from meetings.bot.adapters.meet import MeetAdapter

    async def main():
        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.launch()
            page = await browser.new_page()
            await page.goto(f"{FAKE}?mode=auto")
            await page.evaluate("fake.state('call')")
            adapter = MeetAdapter()
            notice = "Lab Notetaker would like to record. Reply 'allow'. Type 'stop recording'."
            await adapter.post_chat(page, notice)
            pending = await adapter.chat_messages(page)
            await page.wait_for_timeout(500)  # the saved copy replaces it
            await page.evaluate("fake.say('Sara', 'allow')")
            saved = await adapter.chat_messages(page)
            await browser.close()
            return pending, saved

    pending, saved = asyncio.run(main())
    assert [(m.text, m.from_bot) for m in pending] == [(
        "Lab Notetaker would like to record. Reply 'allow'. Type 'stop recording'.", True
    )]  # fmt: skip
    assert [(m.text, m.from_bot) for m in saved] == [
        ("Lab Notetaker would like to record. Reply 'allow'. Type 'stop recording'.", True),
        ("allow", False),  # not "allow keep"
    ]
    assert saved[0].id != pending[0].id


def test_real_meet_tiles_names_speakers_sender_and_devices_off():
    """Mirrors the real Meet page (2026-11-21): names from the tile tooltip, the
    bot's own tile (shown under its Google account name) left out, speaking
    from the indicator class, chat sender from the group header, and the
    in-call camera/mic switched off even though the pre-join click was missed."""
    from meetings.bot.adapters.meet import MeetAdapter

    async def main():
        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.launch()
            page = await browser.new_page()
            await page.goto(f"{FAKE}?mode=auto")
            await page.evaluate("fake.state('call'); fake.join('Sara'); fake.join('علی رضایی')")
            adapter = MeetAdapter()
            adapter.display_name = "Lab Notetaker (recording)"  # not the account name
            await page.evaluate("fake.speaking(['علی رضایی'])")
            roster, speakers = await adapter.roster(page), await adapter.active_speakers(page)
            await page.evaluate("fake.speaking([])")
            quiet = await adapter.active_speakers(page)
            await page.evaluate("fake.say('Sara', 'stop recording')")
            authors = [m.author for m in await adapter.chat_messages(page)]
            await adapter.keep_devices_off(page)
            off = await page.evaluate("[!!window.callCamOff, !!window.callMicOff]")
            await browser.close()
            return roster, speakers, quiet, authors, off

    roster, speakers, quiet, authors, off = asyncio.run(main())
    assert roster == ["Sara", "علی رضایی"]
    assert speakers == ["علی رضایی"] and quiet == []
    assert authors == ["Sara"]
    assert off == [True, True]
