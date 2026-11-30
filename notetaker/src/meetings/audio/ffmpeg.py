"""Thin wrapper over the ffmpeg / ffprobe binaries.

Nothing here does machine learning: the server only converts, finds silences
and cuts (spec §4.1). Parsing is split from execution so it can be tested
without the binaries installed.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


class FfmpegError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Silence:
    start_ms: int
    end_ms: int

    @property
    def mid_ms(self) -> int:
        return (self.start_ms + self.end_ms) // 2


def available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    if not available():
        raise FfmpegError("ffmpeg/ffprobe not found on PATH")
    proc = subprocess.run(args, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        tail = "\n".join(proc.stderr.strip().splitlines()[-5:])
        raise FfmpegError(f"{args[0]} failed ({proc.returncode}): {tail}")
    return proc


def probe_duration_ms(path: Path) -> int:
    proc = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ]
    )
    try:
        return int(round(float(proc.stdout.strip()) * 1000))
    except ValueError as exc:
        raise FfmpegError(f"could not read duration of {path}") from exc


def normalise(source: Path, asr_out: Path, playback_out: Path) -> None:
    """Audio track only: 16 kHz mono FLAC for the AI, 64 kbps Opus for people.

    Video inputs are accepted; their picture is dropped (``-vn``).
    """
    _run(
        [
            "ffmpeg", "-nostdin", "-y", "-i", str(source), "-vn",
            "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
            "-ac", "1", "-ar", "16000", "-c:a", "flac", str(asr_out),
        ]
    )  # fmt: skip
    _run(
        [
            "ffmpeg", "-nostdin", "-y", "-i", str(source), "-vn",
            "-ac", "1", "-c:a", "libopus", "-b:a", "64k", str(playback_out),
        ]
    )  # fmt: skip


_SILENCE_START = re.compile(r"silence_start:\s*(-?[\d.]+)")
_SILENCE_END = re.compile(r"silence_end:\s*([\d.]+)")


def parse_silencedetect(stderr: str, duration_ms: int | None = None) -> list[Silence]:
    """Turn ffmpeg ``silencedetect`` log lines into silence intervals.

    A trailing ``silence_start`` with no matching end means the file ends in
    silence; it is closed at ``duration_ms`` when that is known.
    """
    silences: list[Silence] = []
    pending: float | None = None
    for line in stderr.splitlines():
        if (m := _SILENCE_START.search(line)) is not None:
            pending = max(0.0, float(m.group(1)))
        elif (m := _SILENCE_END.search(line)) is not None and pending is not None:
            silences.append(Silence(int(pending * 1000), int(float(m.group(1)) * 1000)))
            pending = None
    if pending is not None and duration_ms is not None:
        silences.append(Silence(int(pending * 1000), duration_ms))
    return silences


def detect_silences(
    path: Path, *, min_silence_s: float, noise_db: int = -35, duration_ms: int | None = None
) -> list[Silence]:
    proc = _run(
        [
            "ffmpeg", "-nostdin", "-hide_banner", "-i", str(path),
            "-af", f"silencedetect=noise={noise_db}dB:d={min_silence_s}",
            "-f", "null", "-",
        ]
    )  # fmt: skip
    return parse_silencedetect(proc.stderr, duration_ms)


_MEAN_VOL = re.compile(r"mean_volume:\s*(-?[\d.]+)\s*dB")
_MAX_VOL = re.compile(r"max_volume:\s*(-?[\d.]+)\s*dB")


def measure_volume(path: Path) -> tuple[float, float]:
    """``(mean_db, max_db)`` for a file, via ffmpeg ``volumedetect``.

    Pure silence reads about ``-91 dB`` for both; speech peaks well above
    ``-45 dB``. ``-inf`` (a fully empty stream) is reported as ``-120.0``.
    """
    proc = _run(
        [
            "ffmpeg", "-nostdin", "-hide_banner", "-i", str(path),
            "-af", "volumedetect", "-f", "null", "-",
        ]
    )  # fmt: skip
    mean = _MEAN_VOL.search(proc.stderr)
    peak = _MAX_VOL.search(proc.stderr)
    mean_db = float(mean.group(1)) if mean else -120.0
    max_db = float(peak.group(1)) if peak else -120.0
    return mean_db, max_db


def cut(source: Path, start_ms: int, end_ms: int, out: Path) -> None:
    """Re-encode rather than stream-copy so cuts are sample-accurate."""
    _run(
        [
            "ffmpeg", "-nostdin", "-y",
            "-ss", f"{start_ms / 1000:.3f}", "-i", str(source),
            "-t", f"{(end_ms - start_ms) / 1000:.3f}",
            "-ac", "1", "-ar", "16000", "-c:a", "flac", str(out),
        ]
    )  # fmt: skip
