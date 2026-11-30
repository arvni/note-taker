"""Stage bookkeeping: one ``StageRun`` row per (meeting, stage).

A stage that is already ``done`` is skipped unless forced, so re-running a
pipeline after a fix changes only what actually needs to change — and never
re-bills a chunk that was already transcribed. A failing stage records its
error and stops the pipeline for that meeting; it does not touch other meetings.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from common.timeutil import utcnow
from meetings.models import StageRun

logger = logging.getLogger(__name__)

LEASE = timedelta(minutes=30)


def stage_status(session: Session, meeting_id: int, stage: str) -> str | None:
    run = session.scalar(
        select(StageRun).where(StageRun.meeting_id == meeting_id, StageRun.stage == stage)
    )
    return run.status if run else None


def reset_stages(session: Session, meeting_id: int, stages: list[str]) -> None:
    for run in session.scalars(
        select(StageRun).where(StageRun.meeting_id == meeting_id, StageRun.stage.in_(stages))
    ):
        run.status = "pending"
        run.error = None
    session.flush()


def run_stage(session: Session, meeting_id: int, stage: str, work: Callable[[], None]) -> str:
    """Run ``work`` once for this meeting and stage. Returns the final status."""
    run = session.scalar(
        select(StageRun).where(StageRun.meeting_id == meeting_id, StageRun.stage == stage)
    )
    if run is None:
        run = StageRun(meeting_id=meeting_id, stage=stage, status="pending", attempts=0)
        session.add(run)
    if run.status == "done":
        return "skipped"
    if run.status == "running" and run.lease_until and run.lease_until > utcnow():
        return "busy"

    run.status = "running"
    run.attempts += 1
    run.started_at = utcnow()
    run.lease_until = utcnow() + LEASE
    run.error = None
    session.commit()

    try:
        work()
    except Exception as exc:  # recorded, not swallowed silently
        session.rollback()
        run = session.get(StageRun, run.id)
        run.status = "failed"
        run.error = f"{type(exc).__name__}: {exc}"
        run.finished_at = utcnow()
        run.lease_until = None
        session.commit()
        logger.exception("meeting %s stage %s failed", meeting_id, stage)
        return "failed"

    run.status = "done"
    run.finished_at = utcnow()
    run.lease_until = None
    session.commit()
    return "done"
