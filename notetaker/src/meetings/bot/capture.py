"""Audio capture from the PulseAudio null sink the browser plays into.

Runs only inside the bot container (Linux, PulseAudio). The browser is
started with ``PULSE_SINK=<sink>`` so call audio goes to the null sink;
ffmpeg records the sink's monitor at 48 kHz stereo FLAC (spec §3.5).

``start`` returns the monotonic time ffmpeg's first bytes landed. With
``-flush_packets 1`` that is audio time 0 to within output latency (~0.1 s,
measured in the bot container), so the speaker timeline shares the audio's
clock. (Without the flag FLAC output is buffered for seconds, and near-silent
audio can leave the file empty long after recording has begun.)
"""

from __future__ import annotations

import signal
import subprocess
import time
from pathlib import Path
from typing import Protocol


class CaptureError(RuntimeError):
    pass


class AudioCapture(Protocol):
    path: Path | None

    def start(self, path: Path) -> float: ...

    def stop(self) -> None: ...


class PulseCapture:
    def __init__(
        self, source: str = "notetaker_sink.monitor", *, clock=time.monotonic, start_timeout=10.0
    ) -> None:
        self.source = source
        self.clock = clock
        self.start_timeout = start_timeout
        self.path: Path | None = None
        self._proc: subprocess.Popen | None = None

    def start(self, path: Path) -> float:
        self.path = path
        self._proc = subprocess.Popen(
            ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
             "-f", "pulse", "-i", self.source, "-ac", "2", "-ar", "48000",
             "-c:a", "flac", "-flush_packets", "1", str(path)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )  # fmt: skip
        deadline = self.clock() + self.start_timeout
        while self.clock() < deadline:
            if self._proc.poll() is not None:
                err = self._proc.stderr.read().decode(errors="replace") if self._proc.stderr else ""
                raise CaptureError(f"ffmpeg exited: {err.strip()[:500]}")
            if path.exists() and path.stat().st_size > 0:
                return self.clock()
            time.sleep(0.02)
        self.stop()
        raise CaptureError("ffmpeg produced no audio")

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None or proc.poll() is not None:
            return
        # SIGINT is ffmpeg's graceful stop (finalises the FLAC header). Not "q" on
        # stdin: -nostdin makes ffmpeg ignore it.
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=5)
