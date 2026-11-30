"""Record each incoming WebRTC audio stream on its own, beside the mixed capture.

Why: the mixed recording loses *which device* a voice came from, and tile
highlights are a weak stand-in (a mic that picks up the call's own sound
lights its tile while others talk; seen on a real call, 2026-11-21).

What the bot does here is recording only, no analysis: a script installed
before the meeting page loads wraps ``RTCPeerConnection``; every remote audio
track is recorded by the browser's own MediaRecorder (Opus/WebM, the codec
the call already uses) and handed to Python in one-second pieces. Every
250 ms it also logs, per track, the synchronization and contributing sources
(SSRC/CSRC) the browser reports with Meet's own audio levels, which tell
whose audio a track carries at that moment. Transcribing the streams and
mapping sources to people happens later, server side.

Consent is the same as for the mixed capture: nothing is recorded before
``start`` (StartRecording) and a discarded stop deletes the files.

Files, in ``<out_dir>/streams/``: ``track-<n>.webm`` and ``streams.jsonl``
(one JSON object per line: ``track`` when a track appears, ``levels`` with
``t_ms`` on the mixed capture's clock).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import shutil
import time
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger(__name__)

_JS = r"""
(() => {
  if (window.__ntStreams || !window.RTCPeerConnection) return;
  const send = (msg) => { try { window.__ntStream(msg); } catch (e) {} };
  const S = window.__ntStreams = {active: false, tracks: new Map(), timer: null};

  function record(entry) {
    if (entry.recorder || entry.track.readyState === 'ended') return;
    let mr;
    try {
      mr = new MediaRecorder(new MediaStream([entry.track]), {mimeType: 'audio/webm;codecs=opus'});
    } catch (e) { send({type: 'error', id: entry.id, error: String(e)}); return; }
    mr.ondataavailable = (ev) => {
      if (!ev.data || !ev.data.size) return;
      const r = new FileReader();
      r.onload = () => send(
        {type: 'chunk', id: entry.id, data: String(r.result).split(',')[1] || ''});
      r.readAsDataURL(ev.data);
    };
    mr.onstop = () => send({type: 'stopped', id: entry.id});
    mr.start(1000);
    entry.recorder = mr;
  }

  function sample() {
    const rows = [];
    for (const e of S.tracks.values()) {
      if (!e.receiver) continue;
      try {
        for (const s of e.receiver.getSynchronizationSources())
          rows.push({id: e.id, kind: 'ssrc', source: s.source, level: s.audioLevel ?? null});
        for (const s of e.receiver.getContributingSources())
          rows.push({id: e.id, kind: 'csrc', source: s.source, level: s.audioLevel ?? null});
      } catch (err) {}
    }
    if (rows.length) send({type: 'levels', rows});
  }

  S.start = () => {
    S.active = true;
    for (const e of S.tracks.values()) record(e);
    if (!S.timer) S.timer = setInterval(sample, 250);
  };
  S.stop = () => {
    S.active = false;
    clearInterval(S.timer); S.timer = null;
    let n = 0;
    for (const e of S.tracks.values())
      if (e.recorder && e.recorder.state !== 'inactive') { e.recorder.stop(); n++; }
    return n;
  };

  const Orig = window.RTCPeerConnection;
  function Wrapped(...args) {
    const pc = new Orig(...args);
    pc.addEventListener('track', (ev) => {
      const t = ev.track;
      if (!t || t.kind !== 'audio' || S.tracks.has(t.id)) return;
      const entry = {id: t.id, track: t, receiver: ev.receiver, recorder: null};
      S.tracks.set(t.id, entry);
      send({type: 'track', id: t.id, mid: ev.transceiver ? ev.transceiver.mid : null,
            streams: (ev.streams || []).map(s => s.id), label: t.label});
      if (S.active) record(entry);
    });
    return pc;
  }
  Wrapped.prototype = Orig.prototype;
  Object.setPrototypeOf(Wrapped, Orig);
  window.RTCPeerConnection = Wrapped;
  if (window.webkitRTCPeerConnection) window.webkitRTCPeerConnection = Wrapped;
})();
"""


class StreamRecorder:
    """Per-stream recording for one meeting. ``attach`` before the page loads."""

    def __init__(self, out_dir: Path, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.dir = out_dir / "streams"
        self.clock = clock
        self.t0: float | None = None
        self.files: dict[str, Path] = {}
        self.stopped = 0  # recorders that reported their last piece
        self._log = None

    @property
    def active(self) -> bool:
        return self.t0 is not None

    async def attach(self, page) -> None:
        await page.expose_binding("__ntStream", self._on_message)
        await page.add_init_script(_JS)

    def _t_ms(self) -> int:
        return int((self.clock() - self.t0) * 1000) if self.t0 is not None else 0

    def _write(self, row: dict) -> None:
        if self._log is not None:
            self._log.write(json.dumps(row, ensure_ascii=False) + "\n")

    def _on_message(self, _source, msg: dict) -> None:
        kind = msg.get("type")
        track = str(msg.get("id", ""))
        if kind == "track":
            # Seen before recording starts too: kept in memory, logged once active.
            name = f"track-{len(self.files) + 1}.webm"
            self.files.setdefault(track, self.dir / name)
            self._write({"type": "track", "t_ms": self._t_ms(), "file": self.files[track].name,
                         **{k: msg.get(k) for k in ("id", "mid", "streams", "label")}})  # fmt: skip
        elif not self.active:
            return
        elif kind == "chunk" and track in self.files:
            with self.files[track].open("ab") as fh:
                fh.write(base64.b64decode(msg.get("data") or ""))
        elif kind == "levels":
            self._write({"type": "levels", "t_ms": self._t_ms(), "rows": msg.get("rows", [])})
        elif kind == "stopped":
            self.stopped += 1
        elif kind == "error":
            logger.warning("stream %s not recorded: %s", track, msg.get("error"))
            self._write({"type": "error", "t_ms": self._t_ms(), "id": track,
                         "error": msg.get("error")})  # fmt: skip

    async def start(self, page, t0: float) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self._log = (self.dir / "streams.jsonl").open("a", encoding="utf-8")
        self.t0 = t0
        for track, path in self.files.items():  # tracks that arrived before consent
            self._write({"type": "track", "t_ms": 0, "file": path.name, "id": track})
        try:
            await page.evaluate("window.__ntStreams && window.__ntStreams.start()")
        except Exception as exc:  # the mixed capture still runs
            logger.warning("per-stream recording did not start: %s", exc)

    async def stop(self, page, *, keep: bool, wait_s: float = 3.0) -> Path | None:
        """Stop and flush. Returns the streams folder if kept, else deletes it."""
        if not self.active:
            return None
        self.stopped = 0
        try:
            stopping = await page.evaluate("window.__ntStreams ? window.__ntStreams.stop() : 0")
            deadline = time.monotonic() + wait_s
            while self.stopped < stopping and time.monotonic() < deadline:  # last pieces
                await asyncio.sleep(0.1)
        except Exception as exc:  # page gone: keep what arrived
            logger.debug("stream stop: %s", exc)
        self.t0 = None
        if self._log is not None:
            self._log.close()
            self._log = None
        if not keep:
            shutil.rmtree(self.dir, ignore_errors=True)
            return None
        return self.dir if self.dir.exists() else None
