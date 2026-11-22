"""fathom integration: schedule sync, bot pool, Recordings publish, internal API."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from meetings.bot.pool import BotPool
from meetings.exports import plain
from meetings.exports.bundle import load_bundle
from meetings.models import Meeting
from meetings.notes.service import latest_notes
from meetings.publish import folder_name, publish_recording
from meetings.schedule import ScheduledItem, ScheduleRequest, due, expire, reconcile
from meetings.web.app import create_app

NOW = datetime(2026, 11, 20, 9, 0)
MEET = "https://meet.google.com/abc-defg-hij"
TEAMS = "https://teams.microsoft.com/l/meetup-join/19%3ameeting_x"
TOKEN = "t" * 40


def item(key="k1", url=MEET, start=NOW + timedelta(hours=1), **kw) -> ScheduledItem:
    return ScheduledItem(key=key, url=url, title="Ops", starts_at=start, **kw)


def sync(session, policy, *items, now=NOW, horizon=24):
    return reconcile(
        session, ScheduleRequest(meetings=list(items), horizon_hours=horizon), policy, now=now
    )


def get(session, key) -> Meeting:
    return session.scalar(select(Meeting).where(Meeting.external_key == key))


# ------------------------------------------------------------------ schedule
def test_reconcile_adds_updates_and_is_idempotent(msession, mpolicy):
    report = sync(msession, mpolicy, item(attendees=["Ahmed@Lab.test", "sara@lab.test", " "]))
    assert (report.added, report.updated) == (1, 0)
    m = get(msession, "k1")
    assert (m.status, m.platform, m.title) == ("scheduled", "google_meet", "Ops")
    assert m.attendee_emails == ["ahmed@lab.test", "sara@lab.test"]

    again = sync(msession, mpolicy, item(attendees=["sara@lab.test", "ahmed@lab.test"]))
    assert (again.added, again.updated, again.unchanged) == (0, 0, 1)

    moved = sync(msession, mpolicy, item(start=NOW + timedelta(hours=2)))
    assert moved.updated == 1 and get(msession, "k1").scheduled_start == NOW + timedelta(hours=2)


def test_timezone_aware_times_are_stored_as_utc(msession, mpolicy):
    from datetime import timezone

    gst = timezone(timedelta(hours=4))
    sync(msession, mpolicy, item(start=datetime(2026, 11, 20, 14, 0, tzinfo=gst)))
    assert get(msession, "k1").scheduled_start == datetime(2026, 11, 20, 10, 0)


def test_links_without_a_bot_are_skipped(msession, mpolicy):
    report = sync(
        msession,
        mpolicy,
        item("x1", "https://webex.com/meet/abc"),
        item("z1", "https://zoom.us/j/1"),
    )
    assert set(report.skipped) == {"x1", "z1"} and report.added == 0  # z1: no valid meeting id


def test_teams_and_zoom_links_are_scheduled(msession, mpolicy):
    report = sync(msession, mpolicy, item("t1", TEAMS), item("z1", "https://zoom.us/j/85012345678"))
    assert report.added == 2 and not report.skipped
    assert {get(msession, k).platform for k in ("t1", "z1")} == {"teams", "zoom"}


def test_meeting_missing_from_list_is_cancelled_and_can_come_back(msession, mpolicy):
    sync(msession, mpolicy, item("k1"), item("far", start=NOW + timedelta(days=3)))
    report = sync(msession, mpolicy)  # both gone from the calendar
    assert report.cancelled == 1  # "far" is beyond the 24 h horizon: left alone
    assert get(msession, "k1").status == "cancelled"
    assert get(msession, "far").status == "scheduled"

    back = sync(msession, mpolicy, item("k1"))
    assert back.updated == 1 and get(msession, "k1").status == "scheduled"


def test_meeting_the_bot_has_started_is_never_changed(msession, mpolicy):
    sync(msession, mpolicy, item("k1"))
    get(msession, "k1").status = "joining"
    msession.commit()
    report = sync(msession, mpolicy, item("k1", start=NOW + timedelta(hours=5)))
    assert report.unchanged == 1
    assert get(msession, "k1").scheduled_start == NOW + timedelta(hours=1)
    assert sync(msession, mpolicy).cancelled == 0  # dropped from the list: still not touched


def test_due_and_expire(msession, mpolicy):
    sync(
        msession, mpolicy,
        item("soon", start=NOW + timedelta(minutes=1)),
        item("later", start=NOW + timedelta(minutes=30)),
        item("over", start=NOW - timedelta(hours=2), ends_at=NOW - timedelta(hours=1)),
        item("running", start=NOW - timedelta(minutes=10), ends_at=NOW + timedelta(minutes=20)),
        now=NOW - timedelta(hours=3),
    )  # fmt: skip
    assert [m.external_key for m in due(msession, mpolicy, now=NOW)] == ["running", "soon"]
    assert expire(msession, mpolicy, now=NOW) == 1
    assert get(msession, "over").status == "missed"


# ---------------------------------------------------------------------- pool
class FakeProcess:
    def __init__(self):
        self.returncode = None


@pytest.fixture
def pool_env(mengine, mpolicy, msettings, tmp_path):
    factory = sessionmaker(bind=mengine, expire_on_commit=False, future=True)
    settings = msettings.model_copy(update={"bot_profiles_dir": tmp_path / "profiles"})
    profile = settings.bot_profiles_dir / "default"
    (profile / "Default").mkdir(parents=True)
    (profile / "Default" / "Cookies").write_text("signed in")
    (profile / "SingletonLock").write_text("held by another chromium")
    spawned: list[tuple[str, dict, FakeProcess]] = []

    async def spawn(uid, env):
        process = FakeProcess()
        spawned.append((uid, env, process))
        return process

    mpolicy.bot.pool_size = 2
    pool = BotPool(factory, settings, mpolicy, spawn=spawn, clock=lambda: NOW)
    return pool, factory, spawned, settings


def _schedule(factory, policy, n):
    with factory() as session:
        sync(
            session, policy,
            *[item(f"k{i}", start=NOW + timedelta(minutes=i)) for i in range(n)],
            now=NOW - timedelta(hours=1),
        )  # fmt: skip


def test_pool_fills_free_slots_with_own_sink_and_profile(pool_env, mpolicy):
    pool, factory, spawned, settings = pool_env
    _schedule(factory, mpolicy, 3)  # all within the 2-minute join lead
    started = asyncio.run(pool.tick())
    assert len(started) == 2 and len(spawned) == 2  # pool_size
    sinks = {env["MEETINGS_PULSE_SINK"] for _, env, _ in spawned}
    assert sinks == {"notetaker_sink_1", "notetaker_sink_2"}
    profile = spawned[0][1]["MEETINGS_BOT_PROFILES_DIR"]
    copied = settings.bot_profiles_dir / ".slots" / "1" / "default"
    assert profile == str(settings.bot_profiles_dir / ".slots" / "1")
    assert (copied / "Default" / "Cookies").read_text() == "signed in"
    assert not (copied / "SingletonLock").exists()
    with factory() as session:
        assert get(session, "k0").status == "joining" and get(session, "k2").status == "scheduled"

    spawned[0][2].returncode = 0  # first bot done: its slot is reused
    assert asyncio.run(pool.tick()) == [get(factory(), "k2").uid]


def test_pool_marks_a_crashed_bot_failed(pool_env, mpolicy):
    pool, factory, spawned, _ = pool_env
    _schedule(factory, mpolicy, 1)
    asyncio.run(pool.tick())
    spawned[0][2].returncode = -9
    asyncio.run(pool.tick())
    with factory() as session:
        m = get(session, "k0")
        assert m.status == "failed" and "exit code -9" in m.status_detail


def test_pool_without_signed_in_account_fails_meeting(pool_env, mpolicy):
    pool, factory, spawned, settings = pool_env
    import shutil

    shutil.rmtree(settings.bot_profiles_dir / "default")
    _schedule(factory, mpolicy, 1)
    asyncio.run(pool.tick())
    assert spawned == []
    with factory() as session:
        assert "not signed in" in get(session, "k0").status_detail


def test_pool_recovers_meetings_left_joining(pool_env, mpolicy):
    pool, factory, _, _ = pool_env
    _schedule(factory, mpolicy, 1)
    with factory() as session:
        get(session, "k0").status = "joining"
        session.commit()
    assert pool.recover() == 1


# ------------------------------------------------------------------- publish
def test_summary_txt(msession, mpolicy, processed):
    bundle = load_bundle(msession, processed, latest_notes(msession, processed.id), 0.5)
    text = plain.summary_txt(bundle)
    assert "== Overview ==\nResults discussed." in text
    assert "- Release CBC today [00:00:00]" in text
    assert "- Send invoice — Owner: Unknown speaker 1 [00:00:05]" in text


def test_publish_writes_fathom_recordings_folder(msession, processed, tmp_path):
    processed.actual_start = datetime(2026, 11, 20, 9, 5)
    processed.attendee_emails = ["ahmed@lab.test"]
    root = tmp_path / "recordings"
    folder = publish_recording(msession, processed, root)
    assert folder.name == f"2026-11-20_Lab-ops_nt{processed.uid[:12]}"
    files = {p.name for p in folder.iterdir()}
    assert {"metadata.json", "transcript.txt", "summary.docx", "audio.ogg"} <= files
    meta = json.loads((folder / "metadata.json").read_text())
    assert meta["source"] == "notetaker" and meta["dateString"] == "2026-11-20T09:05:00Z"
    assert meta["duration"] == pytest.approx(0.3) and meta["participants"] == ["ahmed@lab.test"]
    assert meta["speakers"] == ["Ahmed", "Guest"]

    processed.title = "جلسه"  # renamed: the old folder is replaced, not duplicated
    again = publish_recording(msession, processed, root)
    assert again.name == f"2026-11-20_meeting_nt{processed.uid[:12]}"
    assert [p.name for p in root.iterdir()] == [again.name]


def test_publish_name_uses_schedule_when_never_started():
    m = Meeting(uid="u" * 32, title="Q4 plan / review", scheduled_start=datetime(2026, 12, 1))
    assert folder_name(m) == "2026-12-01_Q4-plan-review_nt" + "u" * 12


# -------------------------------------------------------------- internal API
def _client(mengine, mpolicy, settings):
    factory = sessionmaker(bind=mengine, expire_on_commit=False, future=True)
    return TestClient(create_app(settings=settings, policy=mpolicy, session_factory=factory))


def test_internal_api_hidden_without_token(mengine, mpolicy, msettings):
    client = _client(mengine, mpolicy, msettings)
    assert client.put("/internal/schedule", json={"meetings": []}).status_code == 404


def test_internal_api_requires_bearer_token(mengine, mpolicy, msettings, msession):
    client = _client(mengine, mpolicy, msettings.model_copy(update={"internal_token": TOKEN}))
    body = {
        "meetings": [
            {"key": "evt-1", "url": MEET, "title": "Ops", "starts_at": "2099-01-01T09:00:00Z",
             "attendees": ["a@lab.test"]},
        ]
    }  # fmt: skip
    assert client.put("/internal/schedule", json=body).status_code == 401
    bad = {"Authorization": "Bearer " + "x" * 40}
    assert client.put("/internal/schedule", json=body, headers=bad).status_code == 401
    auth = {"Authorization": f"Bearer {TOKEN}"}
    response = client.put("/internal/schedule", json=body, headers=auth)
    assert response.status_code == 200 and response.json()["added"] == 1
    listed = client.get("/internal/schedule", headers=auth).json()["meetings"]
    assert listed[0]["key"] == "evt-1" and listed[0]["status"] == "scheduled"
    assert listed[0]["scheduled_start"] == "2099-01-01T09:00:00Z"


def test_null_attendees_are_accepted():
    assert ScheduledItem(key="k", url=MEET, starts_at=NOW, attendees=None).attendees == []


# -------------------------------------------------------------- notify fathom
class FakeResponse:
    def __init__(self, status, text="{}"):
        self.status_code, self.text = status, text


def _published(msession, processed, msettings, tmp_path):
    from meetings.publish import publish_recording

    settings = msettings.model_copy(
        update={"fathom_url": "http://server:8080/", "internal_token": TOKEN}
    )
    publish_recording(msession, processed, tmp_path / "rec")
    return settings


def test_notify_fathom_posts_folder_with_token(msession, processed, msettings, tmp_path):
    from meetings.publish import notify_fathom

    settings = _published(msession, processed, msettings, tmp_path)
    calls = []

    def post(url, **kw):
        calls.append((url, kw))
        return FakeResponse(200)

    assert notify_fathom(msession, processed, settings, post=post, now=NOW)
    url, kw = calls[0]
    assert url == "http://server:8080/internal/notetaker/published"
    assert kw["json"] == {"dir": processed.published_dir}
    assert kw["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert processed.notified_at == NOW
    assert notify_fathom(msession, processed, settings, post=post) and len(calls) == 1  # done


def test_notify_fathom_failure_is_retried_then_given_up(msession, processed, msettings, tmp_path):
    import httpx

    from meetings.publish import notify_fathom, retry_notifications

    settings = _published(msession, processed, msettings, tmp_path)
    processed.published_at = NOW
    attempts = []

    def down(url, **kw):
        attempts.append(1)
        raise httpx.ConnectError("refused")

    assert not notify_fathom(msession, processed, settings, post=down, now=NOW)
    assert "unreachable" in processed.notify_error
    assert retry_notifications(msession, settings, now=NOW + timedelta(minutes=5), post=down) == 0
    assert len(attempts) == 1  # too soon
    retry_notifications(msession, settings, now=NOW + timedelta(minutes=11), post=down)
    assert len(attempts) == 2
    retry_notifications(msession, settings, now=NOW + timedelta(days=2), post=down)
    assert len(attempts) == 2  # gave up after a day

    up = lambda url, **kw: FakeResponse(200)  # noqa: E731
    processed.published_at = NOW + timedelta(minutes=20)
    assert retry_notifications(msession, settings, now=NOW + timedelta(minutes=30), post=up) == 1
    assert processed.notified_at is not None and processed.notify_error is None


def test_republish_keeps_fathoms_sent_marker(msession, processed, tmp_path):
    from meetings.publish import publish_recording

    root = tmp_path / "rec"
    first = publish_recording(msession, processed, root)
    (first / ".notified").write_text("2026-11-20T10:00:00Z")
    processed.title = "Renamed"
    second = publish_recording(msession, processed, root)
    assert second != first and (second / ".notified").exists()


def test_inside_fathom_the_notetaker_sends_no_email(msession, mpolicy, msettings, processed):
    from meetings.pipeline import Pipeline

    class Boom:
        def __call__(self):
            raise AssertionError("must not build a mailer")

    settings = msettings.model_copy(update={"fathom_url": "http://server:8080"})
    Pipeline(msession, settings, mpolicy, mailer_factory=Boom())._stage_deliver(processed)
