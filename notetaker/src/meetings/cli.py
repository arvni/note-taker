"""Command line interface for the meetings service."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Annotated

import typer

from meetings import __version__
from meetings.db import init_db

app = typer.Typer(
    add_completion=False,
    help="Meeting notetaker: record with consent, transcribe, summarise, deliver.",
)


def _configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    for noisy in ("weasyprint", "fontTools"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def echo_json(payload: object) -> None:
    typer.echo(json.dumps(payload, indent=2, default=str, ensure_ascii=False))


@app.callback()
def main(
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Debug logging.")] = False,
) -> None:
    _configure_logging(verbose)


@app.command()
def version() -> None:
    """Print the service version."""
    typer.echo(f"meetings {__version__}")


@app.command("init-db")
def init_db_command() -> None:
    """Create the meetings_* tables. Safe to re-run."""
    init_db()
    typer.echo("meetings tables ready")


def _pipeline(session):
    from meetings.config import get_policy, get_settings
    from meetings.pipeline import Pipeline

    return Pipeline(session, get_settings(), get_policy())


def _meeting(session, ref: str):
    from sqlalchemy import select

    from meetings.models import Meeting

    meeting = session.scalar(
        select(Meeting).where(
            (Meeting.uid == ref) | (Meeting.id == (int(ref) if ref.isdigit() else -1))
        )
    )
    if meeting is None:
        raise typer.BadParameter(f"no meeting {ref!r}")
    return meeting


@app.command()
def upload(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False, help="Audio or video file.")],
    title: Annotated[str, typer.Option(help="Meeting title.")] = "",
    language: Annotated[
        str | None, typer.Option(help="Main language hint: fa, en or ar. Omit for auto.")
    ] = None,
    sensitive: Annotated[
        bool | None,
        typer.Option(
            "--sensitive/--not-sensitive",
            help="Clinical content. Omit to decide from the title keywords.",
        ),
    ] = None,
    organiser: Annotated[str | None, typer.Option(help="Organiser email.")] = None,
    process: Annotated[bool, typer.Option(help="Run the pipeline right away.")] = True,
) -> None:
    """Add a recorded meeting (e.g. an in-person meeting) and process it."""
    from meetings.db import session_scope

    init_db()
    with session_scope() as session:
        pipeline = _pipeline(session)
        meeting = pipeline.create_upload(
            file,
            title=title,
            language_hint=language,
            sensitive=sensitive,
            organiser_email=organiser,
        )
        typer.echo(f"meeting {meeting.id} ({meeting.uid}) sensitive={meeting.sensitive}")
        if process:
            echo_json(pipeline.process(meeting))


@app.command()
def process(
    meeting: Annotated[str, typer.Argument(help="Meeting id or uid.")],
    from_stage: Annotated[str | None, typer.Option(help="Re-run from this stage onwards.")] = None,
) -> None:
    """Run (or resume) the pipeline for one meeting. Finished stages are skipped."""
    from meetings.db import session_scope

    with session_scope() as session:
        echo_json(_pipeline(session).process(_meeting(session, meeting), from_stage=from_stage))


@app.command()
def show(meeting: Annotated[str, typer.Argument(help="Meeting id or uid.")]) -> None:
    """Print a meeting's status, stages and transcript."""
    from sqlalchemy import select

    from common.timeutil import humanize_seconds
    from meetings.db import session_scope
    from meetings.models import StageRun

    with session_scope() as session:
        m = _meeting(session, meeting)
        stages = {
            run.stage: run.status + (f" ({run.error})" if run.error else "")
            for run in session.scalars(select(StageRun).where(StageRun.meeting_id == m.id))
        }
        typer.echo(
            f"{m.title} [{m.status}] lang={m.primary_language} "
            f"duration={humanize_seconds((m.duration_ms or 0) / 1000)} cost=${m.cost_usd:.3f}"
        )
        echo_json(stages)
        for seg in m.segments:
            stamp = humanize_seconds(seg.start_ms / 1000)
            who = seg.speaker.display_name if seg.speaker else (seg.chunk_speaker or "?")
            if seg.is_gap:
                typer.echo(f"[{stamp}] — not transcribed —")
            else:
                typer.echo(f"[{stamp}] {who} ({seg.language}): {seg.text_verbatim}")


@app.command()
def join(
    url: Annotated[str, typer.Argument(help="Meeting link (Google Meet).")],
    title: Annotated[str, typer.Option(help="Meeting title.")] = "",
    organiser: Annotated[str | None, typer.Option(help="Organiser email.")] = None,
) -> None:
    """Send the notetaker into a meeting now. It records only with consent."""
    import asyncio

    from meetings.bot.service import attend, create_meeting
    from meetings.config import get_policy, get_settings
    from meetings.db import session_scope

    init_db()
    settings, policy = get_settings(), get_policy()
    with session_scope() as session:
        meeting = create_meeting(session, url, policy, title=title, organiser_email=organiser)
        typer.echo(f"meeting {meeting.id} ({meeting.uid}) joining {meeting.platform}")
        result = asyncio.run(
            attend(
                session,
                meeting,
                settings=settings,
                policy=policy,
                process=lambda m: echo_json(_pipeline(session).process(m)),
            )
        )
        typer.echo(f"{result.outcome}: {result.reason or 'ok'}")


@app.command()
def attend(uid: Annotated[str, typer.Argument(help="Meeting uid (scheduled by fathom).")]) -> None:
    """Join a scheduled meeting and process it. Started by the bot pool, one per call."""
    import asyncio

    from sqlalchemy import select

    from meetings.bot.service import attend as attend_meeting
    from meetings.config import get_policy, get_settings
    from meetings.db import session_scope
    from meetings.models import Meeting

    settings, policy = get_settings(), get_policy()
    with session_scope() as session:
        meeting = session.scalar(select(Meeting).where(Meeting.uid == uid))
        if meeting is None or meeting.status not in ("scheduled", "joining"):
            typer.echo(f"meeting {uid} is not waiting for a bot", err=True)
            raise typer.Exit(2)
        meeting.status = "joining"
        session.commit()
        try:
            result = asyncio.run(
                attend_meeting(
                    session, meeting, settings=settings, policy=policy,
                    process=lambda m: _pipeline(session).process(m),
                )
            )  # fmt: skip
        except Exception as exc:
            session.rollback()
            meeting.status, meeting.status_detail = "failed", f"bot error: {exc}"[:500]
            session.commit()
            raise
        typer.echo(f"{uid}: {result.outcome} {result.reason or ''}".rstrip())


@app.command("bot-login")
def bot_login(
    platform: Annotated[str, typer.Option(help="google_meet or teams.")] = "google_meet",
    minutes: Annotated[int, typer.Option(help="How long to wait for the sign-in.")] = 15,
) -> None:
    """Sign the bot account in, by hand, in its persistent browser profile.

    In the bot container run with MEETINGS_VNC=1 and a VNC password, connect to
    127.0.0.1:5900, sign in in the browser window, then close the window. The
    session is kept in the bot-profiles volume.
    """
    import asyncio

    from meetings.bot.browser import interactive_login
    from meetings.config import get_policy, get_settings

    settings, policy = get_settings(), get_policy()
    account = policy.accounts.get(platform, "default")
    typer.echo(
        f"A browser window is open on the bot's screen (profile {account!r}). "
        f"Sign in there, then close the window. Waiting up to {minutes} min…"
    )
    ok = asyncio.run(interactive_login(settings, account, platform, minutes=minutes))
    typer.echo("signed in" if ok else "not signed in: run bot-login again")
    raise typer.Exit(0 if ok else 1)


@app.command()
def serve(
    host: Annotated[str, typer.Option(help="Bind address.")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Port.")] = 8001,
) -> None:
    """Serve the review and share pages.

    Localhost by default: the review pages have no login of their own and are
    meant to sit behind the lab's reverse proxy. Only /share/<token> is meant
    to be reachable by attendees.
    """
    import uvicorn

    init_db()
    uvicorn.run("meetings.web.app:app_from_env", factory=True, host=host, port=port)


if __name__ == "__main__":  # `python -m meetings.cli` (the bot pool uses this)
    app()
