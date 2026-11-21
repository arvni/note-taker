"""Per-stream recording (bot/streams.py) against real WebRTC tracks in Chromium."""

from __future__ import annotations

import asyncio
import json
import time

from meetings.bot.streams import StreamRecorder
from tests.meetings.test_bot import FAKE, browser_run

WEBM_MAGIC = b"\x1a\x45\xdf\xa3"


def _rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_each_remote_track_is_recorded_from_start_only(tmp_path):
    async def scenario(page):
        rec = StreamRecorder(tmp_path)
        await rec.attach(page)
        await page.goto(f"{FAKE}?mode=auto")
        await page.evaluate("fake.webrtc([440, 660])")  # tracks arrive before consent
        await asyncio.sleep(1.5)
        before = list(tmp_path.glob("streams/*.webm"))
        await rec.start(page, time.monotonic())
        await asyncio.sleep(2.5)
        kept = await rec.stop(page, keep=True)
        return before, kept

    before, kept = browser_run(scenario)
    assert before == []  # nothing recorded before StartRecording
    assert kept == tmp_path / "streams"
    files = sorted(kept.glob("track-*.webm"))
    assert [f.name for f in files] == ["track-1.webm", "track-2.webm"]
    for f in files:
        data = f.read_bytes()
        assert data[:4] == WEBM_MAGIC and len(data) > 1000
    rows = _rows(kept / "streams.jsonl")
    assert {r["file"] for r in rows if r["type"] == "track"} == {"track-1.webm", "track-2.webm"}
    levels = [x for r in rows if r["type"] == "levels" for x in r["rows"]]
    assert levels and {x["kind"] for x in levels} >= {"ssrc"}
    assert len({x["id"] for x in levels}) == 2  # both tracks reported


def test_discarded_stop_leaves_no_stream_files(tmp_path):
    async def scenario(page):
        rec = StreamRecorder(tmp_path)
        await rec.attach(page)
        await page.goto(f"{FAKE}?mode=auto")
        await page.evaluate("fake.webrtc([440])")
        await rec.start(page, time.monotonic())
        await asyncio.sleep(1.5)
        return await rec.stop(page, keep=False)

    assert browser_run(scenario) is None
    assert not (tmp_path / "streams").exists()


def test_runner_records_streams_with_consent_and_follows_on_stop(tmp_path):
    from tests.meetings.test_bot import fast_policy, run_scenario

    steps = [
        (1, "fake.admit(); fake.join('Sara'); fake.webrtc([440])"),
        (3, "fake.say('Sara', 'stop recording')"),
    ]
    kept, _, _ = run_scenario(
        tmp_path / "a", "lobby", steps, streams=StreamRecorder(tmp_path / "a" / "bot")
    )
    assert kept.streams_dir == tmp_path / "a" / "bot" / "streams"
    assert (kept.streams_dir / "streams.jsonl").exists()

    policy = fast_policy()
    policy.consent.on_stop = "discard"
    gone, _, _ = run_scenario(
        tmp_path / "b", "lobby", steps, policy, streams=StreamRecorder(tmp_path / "b" / "bot")
    )
    assert gone.streams_dir is None and not (tmp_path / "b" / "bot" / "streams").exists()
