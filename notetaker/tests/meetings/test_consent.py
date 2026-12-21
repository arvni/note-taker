"""Consent state machine (spec §3.4.1): every path."""

from __future__ import annotations

import pydantic
import pytest

from meetings.bot.consent import (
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
    is_allow,
    is_stop,
)
from meetings.config import ConsentPolicy, MeetingsPolicy


@pytest.fixture
def policy() -> MeetingsPolicy:
    """The optional strict mode: auto-admission needs an "allow" in chat."""
    p = MeetingsPolicy()
    p.consent.require_chat_allow_if_auto_admitted = True
    return p


def machine(policy):
    return ConsentMachine(policy, started_at=0.0)


def recording_via_host(policy):
    m = machine(policy)
    m.handle(InLobby(), 1)
    m.handle(Admitted(automatically=False), 30)
    return m


def awaiting(policy):
    m = machine(policy)
    assert m.handle(Admitted(automatically=True), 5) == [PostNotice("consent_request")]
    return m


# ------------------------------------------------------------------ gate 1
def test_host_admission_is_consent(policy):
    m = machine(policy)
    m.handle(InLobby(), 1)
    actions = m.handle(Admitted(automatically=False), 30)
    assert actions == [StartRecording(), PostNotice("recording")]
    assert (m.state, m.consent_method, m.consent_by, m.consent_at) == (
        State.RECORDING, "admitted", "the host", 30,
    )  # fmt: skip


def test_denied(policy):
    m = machine(policy)
    m.handle(InLobby(), 1)
    assert m.handle(Denied(), 20) == [Leave("denied by the host")]
    assert m.state == State.NOT_ADMITTED and m.consent_method is None


def test_lobby_timeout_counts_from_lobby_and_never_retries(policy):
    m = machine(policy)
    m.handle(InLobby(), 60)
    assert m.handle(Tick(), 60 + 599) == []
    assert m.handle(Tick(), 60 + 600) == [Leave("not admitted in time")]
    assert m.state == State.NOT_ADMITTED
    assert m.handle(Admitted(automatically=False), 700) == []  # terminal


def test_stuck_joining_also_times_out(policy):
    assert machine(policy).handle(Tick(), 600)[0] == Leave("not admitted in time")


# ------------------------------------------------------------------ gate 2
def test_auto_admission_waits_for_allow_from_a_person(policy):
    m = awaiting(policy)
    assert m.handle(Chat("Lab Notetaker", "allow", from_bot=True), 6) == []
    assert m.handle(Chat("Sara", "I'll allow it later maybe"), 7) == []
    assert m.handle(Chat("Sara", "Allow!"), 8) == [StartRecording(), PostNotice("recording")]
    assert (m.consent_method, m.consent_by, m.consent_at) == ("chat_allow", "Sara", 8)


@pytest.mark.parametrize(
    "word", ["allow", "yes record", "اجازه", "موافقم", "موافق", "سماح", "«موافق»"]
)
def test_every_allow_word(policy, word):
    m = awaiting(policy)
    m.handle(Chat("Ahmed", word), 9)
    assert m.state == State.RECORDING


def test_no_allow_in_time_declines(policy):
    m = awaiting(policy)
    assert m.handle(Tick(), 5 + 299) == []
    assert m.handle(Tick(), 5 + 300) == [Leave("nobody allowed in time")]
    assert m.state == State.CONSENT_DECLINED


@pytest.mark.parametrize(
    "text", ["no", "No.", "stop recording", "please STOP recording", "توقف", "ضبط نکن", "أوقف"]
)
def test_decline_before_recording(policy, text):
    m = awaiting(policy)
    actions = m.handle(Chat("Fatma", text), 9)
    assert actions == [Leave("declined by Fatma")]
    assert m.state == State.CONSENT_DECLINED and m.stopped_by == "Fatma"


def test_stop_beats_allow_in_one_message(policy):
    m = awaiting(policy)
    m.handle(Chat("Fatma", "allow? no, stop recording"), 9)
    assert m.state == State.CONSENT_DECLINED


def test_removed_or_ended_before_consent(policy):
    m = awaiting(policy)
    m.handle(Removed(), 9)
    assert m.state == State.CONSENT_DECLINED
    m = awaiting(policy)
    m.handle(MeetingEnded(), 9)
    assert m.state == State.CONSENT_DECLINED


def test_everyone_leaving_while_awaiting(policy):
    m = awaiting(policy)
    m.handle(Roster(others=()), 10)
    assert m.handle(Tick(), 10 + 120) == [Leave("everyone left")]


def test_late_joiner_sees_the_request_again(policy):
    m = awaiting(policy)
    assert m.handle(Roster(("Sara", "Ali"), joined=("Ali",)), 20) == [PostNotice("consent_request")]


def test_default_auto_admission_records_at_once_and_announces():
    m = ConsentMachine(MeetingsPolicy(), started_at=0.0)
    assert m.handle(Admitted(automatically=True), 5) == [StartRecording(), PostNotice("recording")]
    assert (m.state, m.consent_method, m.consent_at) == (State.RECORDING, "joined", 5)
    m.handle(Chat("Sara", "stop recording"), 9)  # anyone can still stop it
    assert m.state == State.STOPPED_BY_ATTENDEE


def test_admission_itself_cannot_be_switched_off():
    with pytest.raises(pydantic.ValidationError):
        ConsentPolicy(require_admission=False)


# ------------------------------------------------------------- recording
def test_stop_keeps_what_was_recorded_by_default(policy):
    """Decision 2026-11-21: a stop ends the recording but keeps the part before it."""
    m = recording_via_host(policy)
    actions = m.handle(Chat("Ali", "Stop recording please"), 100)
    assert actions == [PostNotice("stopped"), StopRecording(keep=True), Leave("stopped by Ali")]
    assert m.state == State.STOPPED_BY_ATTENDEE and m.keep_audio is True


def test_discard_on_stop_policy(policy):
    policy.consent.on_stop = "discard"
    m = recording_via_host(policy)
    assert StopRecording(keep=False) in m.handle(Chat("Ali", "توقف"), 100)
    assert m.keep_audio is False


def test_removed_by_host_is_a_stop(policy):
    m = recording_via_host(policy)
    assert m.handle(Removed(), 100) == [
        StopRecording(keep=True),
        Leave("removed from the meeting"),
    ]
    assert m.stopped_by == "the host (removed the notetaker)"


def test_bot_own_message_never_stops(policy):
    m = recording_via_host(policy)
    assert m.handle(Chat("You", "Type 'stop recording' to stop", from_bot=True), 50) == []
    assert m.state == State.RECORDING


def test_ordinary_chat_does_not_stop(policy):
    m = recording_via_host(policy)
    for text in ["I know", "no problem", "nothing to add", "we should stop recordings of samples"]:
        m.handle(Chat("Ali", text), 50)
    assert m.state == State.RECORDING


def test_meeting_end_keeps_audio(policy):
    m = recording_via_host(policy)
    assert m.handle(MeetingEnded(), 500) == [StopRecording(keep=True), Leave("meeting ended")]
    assert m.state == State.CAPTURED and m.keep_audio


def test_alone_for_two_minutes_leaves_and_keeps(policy):
    m = recording_via_host(policy)
    m.handle(Roster(others=()), 200)
    m.handle(Roster(others=("Sara",)), 250)  # someone came back: timer resets
    m.handle(Roster(others=()), 300)
    assert m.handle(Tick(), 300 + 119) == []
    assert m.handle(Tick(), 300 + 120) == [StopRecording(keep=True), Leave("alone in the meeting")]


def test_only_other_notetaker_counts_as_alone(policy):
    # A room whose only other occupant is another meeting bot (Fireflies) is not
    # a room with a person: the alone timer runs just as if nobody were there.
    m = recording_via_host(policy)
    m.handle(Roster(others=("Fireflies.ai Notetaker Saina",)), 200)
    assert m.handle(Tick(), 200 + 120) == [StopRecording(keep=True), Leave("alone in the meeting")]


def test_a_real_person_with_a_notetaker_keeps_recording(policy):
    m = recording_via_host(policy)
    m.handle(Roster(others=("Fireflies.ai Notetaker", "Ali Ghasemi")), 200)
    assert m.handle(Tick(), 200 + 600) == []  # Ali is present: never alone


def test_hard_cap(policy):
    m = recording_via_host(policy)
    assert m.handle(Tick(), 30 + 4 * 3600) == [
        StopRecording(keep=True),
        Leave("maximum length reached"),
    ]


def test_per_meeting_cap_overrides_the_hard_cap(policy):
    # A standing room nobody closes is left after the meeting's own length plus
    # the overrun grace (passed as max_minutes), well before the 4-hour cap.
    m = ConsentMachine(policy, started_at=0.0, max_minutes=90)
    m.handle(InLobby(), 1)
    m.handle(Admitted(automatically=False), 30)  # recording since 30
    assert m.handle(Tick(), 30 + 90 * 60 - 1) == []
    assert m.handle(Tick(), 30 + 90 * 60) == [
        StopRecording(keep=True),
        Leave("maximum length reached"),
    ]


def test_renotice_on_join_while_recording(policy):
    m = recording_via_host(policy)
    assert m.handle(Roster(("Sara", "Ali"), joined=("Ali",)), 60) == [PostNotice("recording")]
    policy.consent.renotice_on_join = False
    assert m.handle(Roster(("Sara", "Ali", "Mo"), joined=("Mo",)), 70) == []


# --------------------------------------------------------------- matching
def test_word_matching_rules():
    allow = ["allow", "yes record", "موافق"]
    assert (
        is_allow(" ALLOW ", allow) and is_allow("yes, record", allow) and is_allow("موافق.", allow)
    )
    assert not is_allow("allow me to add", allow) and not is_allow("", allow)
    stop = ["stop recording", "no", "توقف"]
    assert is_stop("no", stop) and is_stop("NO!", stop) and is_stop("لطفا توقف کنید", stop)
    assert not is_stop("no way", stop) and not is_stop("I know", stop)
    assert not is_stop("stop recordings", stop)


def test_timers_work_when_the_clock_starts_at_zero(policy):
    m = ConsentMachine(policy, started_at=0.0)
    m.handle(Admitted(automatically=True), 0.0)  # request posted at t=0
    assert m.handle(Tick(), 300.0) == [Leave("nobody allowed in time")]
    m = ConsentMachine(policy, started_at=0.0)
    m.handle(Admitted(automatically=False), 0.0)
    m.handle(Roster(others=()), 0.0)
    assert m.handle(Tick(), 120.0)[-1] == Leave("alone in the meeting")
