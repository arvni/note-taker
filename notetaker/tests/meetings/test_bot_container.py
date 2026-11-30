"""Bot integration inside the bot container (plan M7): real Chromium headed
under Xvfb, call audio through the PulseAudio null sink, recorded by ffmpeg.

Runs only where the container entrypoint has set up audio and display:

    docker run --rm -v "$PWD/tests:/app/tests:ro" -e MEETINGS_IN_BOT_CONTAINER=1 \
        meetings:bot-test pytest -q /app/tests/meetings/test_bot_container.py
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
from pathlib import Path

import pytest

from meetings.bot.adapters.meet import MeetAdapter
from meetings.bot.browser import launch_page
from meetings.bot.capture import PulseCapture
from meetings.bot.runner import run_bot
from meetings.config import MeetingsPolicy, Settings

pytestmark = pytest.mark.skipif(
    os.environ.get("MEETINGS_IN_BOT_CONTAINER") != "1", reason="needs the bot container"
)

FAKE = (Path(__file__).parent / "fake_pages" / "meet.html").as_uri()


def _volume(path: Path, start: float, length: float) -> float:
    """Max volume (dB) of a window of the recording."""
    out = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-ss",
            str(start),
            "-t",
            str(length),
            "-i",
            str(path),
            "-af",
            "volumedetect",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stderr
    return float(re.search(r"max_volume: (-?[\d.]+|-inf) dB", out).group(1).replace("-inf", "-200"))


def test_real_audio_and_timeline(tmp_path):
    async def main():
        settings = Settings(bot_profiles_dir=tmp_path / "profiles", bot_headless=False)
        async with launch_page(settings, "test") as page:
            return await run_bot(
                page,
                MeetAdapter(),
                PulseCapture("notetaker_sink.monitor"),
                MeetingsPolicy(),
                url=f"{FAKE}?mode=lobby&demo=1",
                out_dir=tmp_path / "bot",
            )

    result = asyncio.run(main())
    assert result.outcome == "captured", result.reason
    audio = result.audio_path
    assert audio is not None and audio.stat().st_size > 10_000

    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=sample_rate,channels:format=duration",
            "-of",
            "default=nw=1",
            str(audio),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "sample_rate=48000" in probe and "channels=2" in probe
    duration = float(re.search(r"duration=([\d.]+)", probe).group(1))
    assert 5.5 < duration < 8.5, probe  # admitted at ~1 s, ended at 8 s

    # The tone and Sara's highlight were switched on and off together on the page.
    # Where the tone is in the recording is where her span must be.
    from meetings.audio.ffmpeg import detect_silences

    silences = detect_silences(
        audio, min_silence_s=0.3, noise_db=-50, duration_ms=int(duration * 1000)
    )
    leading = min(silences, key=lambda s: s.start_ms)
    trailing = [s for s in silences if s.start_ms > leading.end_ms]
    onset, offset = leading.end_ms, trailing[0].start_ms
    assert 2500 <= offset - onset <= 3500, (onset, offset)  # ~3 s of tone
    assert _volume(audio, (onset + 500) / 1000, 1.5) > -30, "call audio did not reach the recording"

    (sara,) = [s for s in result.spans if s["name"] == "Sara"]
    # 250 ms sampling plus page/audio latency
    assert abs(sara["start_ms"] - onset) <= 450, (sara, onset)
    assert abs(sara["end_ms"] - offset) <= 450, (sara, offset)
