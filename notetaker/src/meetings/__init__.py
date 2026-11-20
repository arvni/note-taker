"""Meeting notetaker.

fathom's in-house recording source, next to Fathom and Fireflies. It joins
meetings (only with the attendees' consent), records them, has a cloud AI
transcribe them, and writes notes and exports. fathom's Go side decides which
meetings to join and owns the UI. The single send path in this package is
:mod:`meetings.delivery`; it moves to fathom's Go email sender (docs/notetaker).

See ``docs/notetaker/spec.md`` and ``docs/notetaker/plan.md`` in the repo root.
"""

__version__ = "0.1.0"
