"""Teams and Zoom adapters: routing, link handling, and the bot's whole run
against fake Teams/Zoom pages (same scenarios as Meet in test_bot.py).

As for Meet, these prove the bot's logic and the adapters' handling of each
screen, not that the selectors match today's Teams/Zoom: that needs real calls.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from meetings.bot.adapters import adapter_for, needs_account
from meetings.bot.adapters.base import AdapterError
from meetings.bot.adapters.teams import TeamsAdapter
from meetings.bot.adapters.teams import web_url as teams_url
from meetings.bot.adapters.web import clean_name
from meetings.bot.adapters.zoom import ZoomAdapter
from meetings.bot.adapters.zoom import web_url as zoom_url
from meetings.bot.runner import run_bot
from tests.meetings.test_bot import FakeCapture, Script, browser_run, fast_policy

PAGES = Path(__file__).parent / "fake_pages"
PLATFORMS = {"teams": TeamsAdapter, "zoom": ZoomAdapter}


# ------------------------------------------------------------------ routing
@pytest.mark.parametrize(
    ("url", "platform"),
    [
        (
            "https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc%40thread.v2/0?context=%7b%7d",
            "teams",
        ),  # noqa: E501
        ("https://teams.microsoft.com/meet/123456789?p=abc", "teams"),
        ("https://teams.live.com/meet/9876543210?p=xyz", "teams"),
        ("https://zoom.us/j/1234567890?pwd=abc", "zoom"),
        ("https://us02web.zoom.us/j/85012345678?pwd=abc.1", "zoom"),
        ("https://company.zoom.us/wc/join/85012345678", "zoom"),
        ("https://meet.google.com/abc-defg-hij", "google_meet"),
    ],
)
def test_links_route_to_their_platform(url, platform):
    assert adapter_for(url).platform == platform


@pytest.mark.parametrize(
    "url",
    [
        "http://zoom.us/j/1234567890",  # not https
        "https://zoom.us.evil.example/j/1234567890",
        "https://evilzoom.us/j/1234567890",
        "https://zoom.us/my/someone",  # personal room alias: no meeting id
        "https://teams.microsoft.com/",
        "https://teams.microsoft.com.evil.example/meet/123",
        "https://teams.microsoft.com/l/channel/abc",
    ],
)
def test_lookalike_links_are_refused(url):
    with pytest.raises(ValueError):
        adapter_for(url)


def test_web_client_links():
    assert zoom_url("https://us02web.zoom.us/j/85012345678?pwd=abc.1&uname=x") == (
        "https://app.zoom.us/wc/85012345678/join?pwd=abc.1"
    )
    assert zoom_url("https://zoom.us/j/1234567890") == "https://app.zoom.us/wc/1234567890/join"
    url = teams_url("https://teams.microsoft.com/meet/123?p=abc&msLaunch=true")
    assert "p=abc" in url and "msLaunch=false" in url and "suppressPrompt=true" in url
    assert teams_url("file:///x/teams.html?mode=auto") == "file:///x/teams.html?mode=auto"


def test_only_meet_needs_a_signed_in_account():
    assert needs_account("google_meet")
    assert not needs_account("teams") and not needs_account("zoom")


@pytest.mark.parametrize(
    ("raw", "name", "is_self"),
    [
        ("Sara Al-Busaidi (Guest)", "Sara Al-Busaidi", False),
        ("Ali (External)", "Ali", False),
        ("Lab Notetaker (recording) (Guest)", "Lab Notetaker (recording)", False),
        ("Arvin Izadi (Host, me)", "Arvin Izadi", True),
        ("Mo (You)", "Mo", True),
        ("  Fatma   ", "Fatma", False),
    ],
)
def test_platform_name_tags_are_removed(raw, name, is_self):
    assert clean_name(raw) == (name, is_self)


# ------------------------------------------------------------- with browser
def run(platform, tmp_path, mode, steps, policy=None, adapter=None):
    policy = policy or fast_policy()
    url = (PAGES / f"{platform}.html").as_uri() + f"?mode={mode}"

    async def scenario(page):
        script = Script(page, steps)
        capture = FakeCapture(script.clock)
        result = await run_bot(
            page,
            adapter or PLATFORMS[platform](),
            capture,
            policy,
            url=url,
            out_dir=tmp_path / "bot",
            clock=script.clock,
            sleep=script.sleep,
        )
        state = await page.evaluate(
            "({sent: window.sentByBot, mic: !!window.micOff, cam: !!window.camOff,"
            " name: window.joinedAs, audio: !!window.audioJoined, left: !!window.left,"
            " callMic: !!window.callMicOff})"
        )
        return result, capture, state

    return browser_run(scenario)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_admitted_by_host_names_speakers_until_meeting_ends(platform, tmp_path):
    result, capture, page = run(
        platform,
        tmp_path,
        "lobby",
        [
            (2, "fake.admit(); fake.join('Sara (Guest)'); fake.join('Ali')"),
            (3, "fake.speaking(['Sara (Guest)'])"),
            (6, "fake.speaking(['Ali'])"),
            (8, "fake.speaking([])"),
            (10, "fake.end()"),
        ],
    )
    assert result.outcome == "captured" and result.reason == "meeting ended"
    assert (result.platform, result.consent_method) == (platform, "admitted")
    assert page["mic"] and page["cam"] and page["name"] == "Lab Notetaker (recording)"
    assert capture.started == 1 and capture.stopped == 1
    spans = {(s["name"], s["start_ms"], s["end_ms"]) for s in result.spans}
    assert spans == {("Sara", 1000, 4000), ("Ali", 4000, 6000)}
    assert {p["name"] for p in result.roster} == {"Sara", "Ali"}  # never the bot itself
    assert len(page["sent"]) == 1 and "recording" in page["sent"][0]


@pytest.mark.parametrize("platform", PLATFORMS)
def test_denied_records_nothing(platform, tmp_path):
    result, capture, page = run(platform, tmp_path, "lobby", [(5, "fake.deny()")])
    assert result.outcome == "not_admitted" and capture.started == 0 and page["sent"] == []


@pytest.mark.parametrize("platform", PLATFORMS)
def test_let_straight_in_records_and_stops_on_request(platform, tmp_path):
    result, capture, page = run(
        platform,
        tmp_path,
        "auto",
        [(1, "fake.join('Sara')"), (4, "fake.say('Sara', 'stop recording')")],
    )
    assert result.consent_method == "joined" and capture.started == 1
    assert result.outcome == "stopped_by_attendee" and result.stopped_by == "Sara"
    # the bot posts a recording notice, then a "stopped" notice; its own notices,
    # read back from chat, must never stop the recording themselves
    assert "recording" in page["sent"][0].lower() and "Recording stopped" in page["sent"][-1]


@pytest.mark.parametrize("platform", PLATFORMS)
def test_own_notice_never_stops_the_recording(platform, tmp_path):
    result, _, page = run(platform, tmp_path, "auto", [(1, "fake.join('Sara')"), (6, "fake.end()")])
    assert result.outcome == "captured" and result.reason == "meeting ended"


@pytest.mark.parametrize("platform", PLATFORMS)
def test_removed_and_alone(platform, tmp_path):
    removed, _, _ = run(
        platform,
        tmp_path / "a",
        "lobby",
        [(1, "fake.admit(); fake.join('Sara')"), (4, "fake.remove()")],
    )
    assert removed.outcome == "stopped_by_attendee" and removed.audio_path is not None
    alone, _, _ = run(
        platform,
        tmp_path / "b",
        "lobby",
        [(1, "fake.admit(); fake.join('Sara')"), (5, "fake.leaveCall('Sara')")],
    )
    assert alone.outcome == "captured" and alone.reason == "alone in the meeting"


def test_teams_launcher_is_skipped_through(tmp_path):
    result, capture, page = run(
        "teams", tmp_path, "launcher", [(1, "fake.admit()"), (3, "fake.end()")]
    )
    assert page["name"] == "Lab Notetaker (recording)" and capture.started == 1


def test_teams_without_guest_access_fails_clearly(tmp_path):
    result, capture, _ = run("teams", tmp_path, "blocked", [])
    assert result.outcome == "failed" and "guests" in result.reason and capture.started == 0


def test_teams_mic_turned_back_on_is_muted_again(tmp_path):
    result, _, page = run(
        "teams",
        tmp_path,
        "auto",
        [
            (1, "fake.join('Sara'); document.getElementById('microphone-button')"
                ".setAttribute('aria-label', 'Mute mic (Ctrl+Shift+M)');"
                "document.getElementById('microphone-button').onclick ="
                " () => { window.callMicOff = true; document.getElementById('microphone-button')"
                ".setAttribute('aria-label', 'Unmute mic'); }"),
            (4, "fake.end()"),
        ],
    )  # fmt: skip
    assert result.outcome == "captured" and page["callMic"]


def test_zoom_joins_computer_audio_and_confirms_leaving(tmp_path):
    result, _, page = run(
        "zoom",
        tmp_path,
        "lobby",
        [(1, "fake.admit(); fake.join('Sara')"), (5, "fake.leaveCall('Sara')")],
    )
    assert page["audio"], "nothing is heard in Zoom without 'Join Audio by Computer'"
    assert result.reason == "alone in the meeting" and page["left"]  # "Leave Meeting" confirmed


def test_zoom_sign_in_only_and_missing_passcode_fail_clearly(tmp_path):
    signin, _, _ = run("zoom", tmp_path / "a", "signin", [])
    assert signin.outcome == "failed" and "signed-in Zoom users" in signin.reason
    nopwd, _, _ = run("zoom", tmp_path / "b", "nopwd", [])
    assert nopwd.outcome == "failed" and "passcode" in nopwd.reason


def test_adapter_errors_are_adapter_errors():
    assert issubclass(AdapterError, RuntimeError)
