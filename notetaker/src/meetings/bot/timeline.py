"""Turn 250 ms samples into speaker spans and a roster (spec §5.3). Pure.

All times are milliseconds on the *recording* clock: 0 is the moment audio
capture started, measured with the same monotonic clock as the samples, so
the AI's word times and these spans line up (the UI lag is corrected later,
in :mod:`meetings.speakers.match`).
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Span:
    name: str
    start_ms: int
    end_ms: int


@dataclass(slots=True)
class Presence:
    name: str
    joined_ms: int
    left_ms: int | None = None


@dataclass
class TimelineRecorder:
    # A highlight that flickers off for up to this long is treated as continuous.
    bridge_ms: int = 500
    spans: list[Span] = field(default_factory=list)
    presence: dict[str, Presence] = field(default_factory=dict)
    _open: dict[str, int] = field(default_factory=dict)  # name → start
    _last_end: dict[str, int] = field(default_factory=dict)  # name → index in spans

    def sample_speakers(self, t_ms: int, speaking: set[str]) -> None:
        for name in list(self._open):
            if name not in speaking:
                self._close(name, t_ms)
        for name in speaking:
            if name in self._open:
                continue
            index = self._last_end.get(name)
            if index is not None and t_ms - self.spans[index].end_ms <= self.bridge_ms:
                # reopen the previous span instead of starting a new one
                self._open[name] = self.spans[index].start_ms
                self.spans.pop(index)
                self._reindex()
            else:
                self._open[name] = t_ms

    def sample_roster(self, t_ms: int, present: set[str]) -> None:
        for name in present:
            entry = self.presence.get(name)
            if entry is None:
                self.presence[name] = Presence(name, max(0, t_ms))
            elif entry.left_ms is not None:
                entry.left_ms = None  # rejoined
        for name, entry in self.presence.items():
            if name not in present and entry.left_ms is None:
                entry.left_ms = max(0, t_ms)

    def finish(self, t_ms: int) -> None:
        for name in list(self._open):
            self._close(name, t_ms)
        for entry in self.presence.values():
            if entry.left_ms is None:
                entry.left_ms = max(0, t_ms)

    def _close(self, name: str, t_ms: int) -> None:
        start = self._open.pop(name)
        if t_ms > start:
            self.spans.append(Span(name, start, t_ms))
            self._last_end[name] = len(self.spans) - 1

    def _reindex(self) -> None:
        self._last_end = {}
        for i, span in enumerate(self.spans):
            self._last_end[span.name] = i
