"""Review and share pages (spec §6.3; plan M5).

Two audiences:

* ``/meetings/...`` — the organiser's review: rename speakers, edit notes,
  pick recipients, Send. No authentication of its own: it is deployed behind
  the lab's reverse proxy like the monitor dashboard, which also supplies the
  reviewer's email in ``settings.reviewer_header`` for the delivery record.
  Because a POST here can send email, cross-site form posts are refused.
* ``/share/<token>`` — what attendees open from the email: read-only notes,
  transcript and recording, authorised by the signed, expiring token alone.
"""

from __future__ import annotations

import asyncio
import hmac
import re
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlsplit

from pydantic import BaseModel

from fastapi import APIRouter, Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from common.timeutil import utcnow
from meetings import __version__
from meetings.asr.providers import is_sensitive
from meetings.bot.adapters import adapter_for
from meetings.config import MeetingsPolicy, Settings, get_policy, get_settings
from meetings.delivery.mailer import Mailer, MailerUnavailable, build_mailer
from meetings.delivery.recipients import is_internal
from meetings.delivery.service import NothingToSend, default_recipients, send_notes
from meetings.exports.bundle import clock, load_bundle
from meetings.exports.pdf import direction
from meetings.exports.service import latest_artifacts
from meetings.media import MediaStore
from meetings.models import Capture, Delivery, Meeting, SpeakerTrack
from meetings.notes.service import latest_notes
from meetings.review import edit_notes, rename
from meetings.schedule import ScheduleRequest, reconcile
from meetings.sharing import ShareLinkInvalid, verify_token

TEMPLATES_DIR = Path(__file__).parent / "templates"
_UID = re.compile(r"^[0-9a-f]{32}$")
_ITEM_FIELD = re.compile(r"^(decision|question|action)_(\d+|new)_(text|task|owner|due|ids|delete)$")


def get_session(request: Request):
    """Request-scoped session. Committed on success, rolled back on error."""
    session = request.app.state.session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


SessionDep = Annotated[Session, Depends(get_session)]


def create_app(
    *,
    settings: Settings | None = None,
    policy: MeetingsPolicy | None = None,
    session_factory: sessionmaker[Session] | None = None,
    mailer_factory: Callable[[], Mailer] | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    policy = policy or get_policy()
    if session_factory is None:
        from meetings.db import get_session_factory, init_db

        init_db()
        session_factory = get_session_factory()
    media = MediaStore(settings.media_dir)
    make_mailer = mailer_factory or (lambda: build_mailer(settings.smtp))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        task = None
        if settings.bot_pool:
            from meetings.bot.pool import BotPool

            task = asyncio.create_task(BotPool(session_factory, settings, policy).run())
        yield
        if task is not None:
            task.cancel()

    app = FastAPI(
        title="meetings", version=__version__, docs_url=None, redoc_url=None, lifespan=lifespan
    )
    app.state.session_factory = session_factory
    app.include_router(internal_router(settings, policy))
    prefix = settings.ui_prefix.rstrip("/")
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.globals.update(clock=clock, direction=direction, prefix=prefix)

    def meeting_or_404(session: Session, uid: str) -> Meeting:
        if not _UID.match(uid):
            raise HTTPException(404)
        meeting = session.scalar(select(Meeting).where(Meeting.uid == uid))
        if meeting is None:
            raise HTTPException(404)
        return meeting

    def same_origin(request: Request) -> None:
        """Refuse cross-site form posts (this page can send email)."""
        source = request.headers.get("origin") or request.headers.get("referer")
        if not source:
            return  # non-browser client
        expected = {request.headers.get("host", ""), urlsplit(settings.base_url).netloc}
        if urlsplit(source).netloc not in expected:
            raise HTTPException(403, "cross-site request refused")

    def reviewer(request: Request, typed: str = "") -> str | None:
        return request.headers.get(settings.reviewer_header) or (typed.strip() or None)

    def page_context(session: Session, meeting: Meeting) -> dict:
        notes = latest_notes(session, meeting.id)
        bundle = load_bundle(session, meeting, notes, policy.arabic.review_threshold)
        speakers = sorted({s.speaker for s in bundle.segments if not s.is_gap})
        return {
            "meeting": meeting,
            "bundle": bundle,
            "notes": notes,
            "speakers": speakers,
            "artifacts": latest_artifacts(session, meeting.id),
            "has_audio": _playback(session, meeting) is not None,
        }

    def redirect(uid: str, message: str) -> RedirectResponse:
        return RedirectResponse(f"{prefix}/meetings/{uid}?msg={quote(message)}", status_code=303)

    # --- health / list ------------------------------------------------------
    @app.get("/health")
    def health() -> dict:
        return {"ok": True, "version": __version__}

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, session: SessionDep, msg: str = ""):
        meetings = list(
            session.scalars(select(Meeting).order_by(Meeting.created_at.desc()).limit(200))
        )
        return templates.TemplateResponse(
            request, "index.html", {"meetings": meetings, "message": msg}
        )

    # --- request to join (on demand) -----------------------------------------
    @app.post("/meetings/join")
    def join_route(
        request: Request,
        session: SessionDep,
        url: Annotated[str, Form()],
        title: Annotated[str, Form()] = "",
    ):
        same_origin(request)
        try:
            meeting, created = create_adhoc(session, policy, url.strip(), title=title)
        except ValueError as exc:
            return RedirectResponse(
                f"{prefix}/?msg={quote(f'Not joined: {exc}')}", status_code=303
            )
        msg = (
            "Requested to join; the bot joins within ~15 seconds."
            if created
            else "A bot is already joining this meeting — opening it."
        )
        return redirect(meeting.uid, msg)

    @app.post("/meetings/{uid}/rejoin")
    def rejoin_route(request: Request, uid: str, session: SessionDep):
        same_origin(request)
        meeting = meeting_or_404(session, uid)
        if not meeting.url:
            return redirect(uid, "Not joined: this meeting has no join link.")
        try:
            fresh, created = create_adhoc(session, policy, meeting.url, title=meeting.title)
        except ValueError as exc:
            return redirect(uid, f"Not joined: {exc}")
        msg = (
            "Requested to join; the bot joins within ~15 seconds."
            if created
            else "A bot is already joining this meeting — opening it."
        )
        return redirect(fresh.uid, msg)

    # --- review ---------------------------------------------------------------
    @app.get("/meetings/{uid}", response_class=HTMLResponse)
    def review_page(request: Request, uid: str, session: SessionDep, msg: str = ""):
        meeting = meeting_or_404(session, uid)
        context = page_context(session, meeting)
        tracks = list(
            session.scalars(
                select(SpeakerTrack)
                .where(SpeakerTrack.meeting_id == meeting.id)
                .order_by(SpeakerTrack.label)
            )
        )
        deliveries = list(
            session.scalars(
                select(Delivery)
                .where(Delivery.meeting_id == meeting.id)
                .order_by(Delivery.created_at.desc())
            )
        )
        recipients = [
            {"email": e, "internal": is_internal(e, policy.delivery.internal_domains)}
            for e in default_recipients(session, meeting)
        ]
        context.update(
            tracks=tracks,
            deliveries=deliveries,
            recipients=recipients,
            allow_external=policy.delivery.allow_external_recipients,
            reviewer=request.headers.get(settings.reviewer_header, ""),
            message=msg,
            mode="review",
        )
        return templates.TemplateResponse(request, "meeting.html", context)

    @app.post("/meetings/{uid}/speakers")
    def rename_route(
        request: Request,
        uid: str,
        session: SessionDep,
        label: Annotated[str, Form()],
        name: Annotated[str, Form()],
    ):
        same_origin(request)
        meeting = meeting_or_404(session, uid)
        try:
            track, run = rename(session, meeting, label, name, policy=policy, media=media)
        except (LookupError, ValueError) as exc:
            return redirect(uid, f"Not renamed: {exc}")
        return redirect(uid, f"Renamed to {track.display_name}; exports v{run.version}")

    @app.post("/meetings/{uid}/notes")
    async def notes_route(request: Request, uid: str, session: SessionDep):
        same_origin(request)
        meeting = meeting_or_404(session, uid)
        form = await request.form()
        try:
            notes, run = edit_notes(
                session, meeting, parse_notes_form(form), policy=policy, media=media
            )
        except LookupError as exc:
            return redirect(uid, str(exc))
        return redirect(uid, f"Notes saved as v{notes.version}; exports v{run.version}")

    @app.post("/meetings/{uid}/send")
    async def send_route(request: Request, uid: str, session: SessionDep):
        same_origin(request)
        meeting = meeting_or_404(session, uid)
        form = await request.form()
        approver = reviewer(request, str(form.get("approved_by", "")))
        if not approver:
            return redirect(uid, "Not sent: enter your email as the approver")
        recipients = [str(v) for v in form.getlist("to")]
        recipients += re.split(r"[\s,;]+", str(form.get("extra", "")))
        recipients = [r for r in recipients if r.strip()]
        if not recipients:
            return redirect(uid, "Not sent: no recipients selected")
        try:
            mailer = make_mailer()
            report = send_notes(
                session,
                meeting,
                recipients,
                approved_by=approver,
                approved_external=form.get("approve_external") == "yes",
                mailer=mailer,
                settings=settings,
                policy=policy,
            )
        except (MailerUnavailable, NothingToSend) as exc:
            return redirect(uid, f"Not sent: {exc}")
        parts = [f"v{report.version}: sent to {len(report.sent)}"]
        if report.already:
            parts.append(f"already sent to {len(report.already)}")
        if report.refused:
            parts.append("refused " + "; ".join(f"{k} ({v})" for k, v in report.refused.items()))
        if report.failed:
            parts.append(f"failed {', '.join(report.failed)} (retry with Send)")
        return redirect(uid, ", ".join(parts))

    @app.get("/meetings/{uid}/audio")
    def review_audio(uid: str, session: SessionDep):
        return _audio_response(session, meeting_or_404(session, uid))

    @app.get("/meetings/{uid}/files/{name}")
    def review_file(uid: str, name: str, session: SessionDep):
        return _file_response(session, meeting_or_404(session, uid), name)

    # --- share ----------------------------------------------------------------
    def shared(session: Session, token: str) -> Meeting:
        try:
            uid = verify_token(token, settings.share_link_secret)
        except ShareLinkInvalid as exc:
            raise HTTPException(403, f"This link is not valid: {exc}") from exc
        return meeting_or_404(session, uid)

    @app.get("/share/{token}", response_class=HTMLResponse)
    def share_page(request: Request, token: str, session: SessionDep):
        meeting = shared(session, token)
        context = page_context(session, meeting)
        context.update(mode="share", base=f"/share/{token}")
        response = templates.TemplateResponse(request, "meeting.html", context)
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Robots-Tag"] = "noindex"
        return response

    @app.get("/share/{token}/audio")
    def share_audio(token: str, session: SessionDep):
        return _audio_response(session, shared(session, token))

    @app.get("/share/{token}/files/{name}")
    def share_file(token: str, name: str, session: SessionDep):
        return _file_response(session, shared(session, token), name)

    return app


def _playback(session: Session, meeting: Meeting) -> Path | None:
    capture = session.scalar(select(Capture).where(Capture.meeting_id == meeting.id))
    if capture is None or not capture.playback_path:
        return None
    path = Path(capture.playback_path)
    return path if path.exists() else None


def _audio_response(session: Session, meeting: Meeting) -> FileResponse:
    path = _playback(session, meeting)
    if path is None:
        raise HTTPException(404)
    return FileResponse(path, media_type="audio/ogg")  # Range requests are supported


def _file_response(session: Session, meeting: Meeting, name: str) -> FileResponse:
    artifact = next((a for a in latest_artifacts(session, meeting.id) if a.name == name), None)
    if artifact is None or not Path(artifact.path).exists():
        raise HTTPException(404)
    filename = f"{meeting.title[:60]} - {name}".replace("/", "-")
    return FileResponse(artifact.path, filename=filename)


class JoinRequest(BaseModel):
    url: str
    title: str = ""
    organiser_email: str | None = None


# A bot is pending or in the meeting for these statuses: a fresh join request
# for the same link reuses the existing row instead of adding a duplicate.
ADHOC_ACTIVE = ("scheduled", "joining", "waiting_in_lobby", "awaiting_consent", "recording")


def create_adhoc(
    session: Session,
    policy: MeetingsPolicy,
    url: str,
    *,
    title: str = "",
    organiser_email: str | None = None,
    now=None,
) -> tuple[Meeting, bool]:
    """Schedule an on-demand join, returning ``(meeting, created)``. The meeting
    is ``scheduled`` to start now with no ``external_key``, so the bot pool
    attends it within one tick (~15 s) and the schedule reconcile never cancels
    it. If a bot is already pending or in that meeting link, the existing row is
    returned (``created=False``) so repeated clicks don't pile up duplicate rows
    or bots. Raises ``ValueError`` for a link no adapter can join or a platform
    turned off in policy."""
    adapter = adapter_for(url)  # ValueError if the link is not a joinable meeting
    if adapter.platform not in policy.platforms:
        raise ValueError(f"{adapter.platform} is turned off in policy")
    existing = session.scalar(
        select(Meeting)
        .where(Meeting.url == url, Meeting.status.in_(ADHOC_ACTIVE))
        .order_by(Meeting.created_at.desc())
    )
    if existing is not None:
        return existing, False
    now = now or utcnow()
    meeting = Meeting(
        platform=adapter.platform,
        url=url,
        title=title.strip() or "Meeting",
        organiser_email=organiser_email,
        status="scheduled",
        scheduled_start=now,
        scheduled_end=now + timedelta(minutes=policy.bot.assumed_length_minutes),
    )
    meeting.sensitive = is_sensitive(meeting.title, policy.asr.sensitive_keywords)
    session.add(meeting)
    session.commit()
    return meeting, True


def parse_notes_form(form) -> dict:
    """``decision_3_text``, ``action_new_owner`` … → the dict :func:`edit_notes` takes."""
    rows: dict[tuple[str, str], dict] = {}
    overview = str(form.get("overview", ""))
    for key in form.keys():
        match = _ITEM_FIELD.match(key)
        if match:
            kind, index, attr = match.groups()
            rows.setdefault((kind, index), {})[attr] = str(form.get(key, ""))

    def ordered(kind: str) -> list[dict]:
        keys = sorted(
            (k for k in rows if k[0] == kind),
            key=lambda k: (k[1] == "new", int(k[1]) if k[1].isdigit() else 0),
        )
        out = []
        for key in keys:
            row = rows[key]
            if row.get("delete"):
                continue
            row["segment_ids"] = [i for i in row.pop("ids", "").split(",") if i.strip()]
            out.append(row)
        return out

    return {
        "overview": overview,
        "decisions": ordered("decision"),
        "open_questions": ordered("question"),
        "action_items": ordered("action"),
    }


MIN_INTERNAL_TOKEN = 32


def internal_router(settings: Settings, policy: MeetingsPolicy):
    """``/internal/*``: called by fathom's worker, never by a browser.

    Bearer-token auth (``MEETINGS_INTERNAL_TOKEN``, shared with fathom). With no
    token configured every route answers 404, as if it did not exist.
    """
    router = APIRouter(prefix="/internal")

    def authorised(request: Request) -> None:
        token = settings.internal_token
        if len(token) < MIN_INTERNAL_TOKEN:
            raise HTTPException(404)
        sent = request.headers.get("authorization", "")
        if not hmac.compare_digest(sent.encode(), f"Bearer {token}".encode()):
            raise HTTPException(401)

    @router.put("/schedule", dependencies=[Depends(authorised)])
    def put_schedule(body: ScheduleRequest, session: SessionDep) -> dict:
        report = reconcile(session, body, policy, now=utcnow())
        return {
            "added": report.added,
            "updated": report.updated,
            "cancelled": report.cancelled,
            "unchanged": report.unchanged,
            "skipped": report.skipped,
        }

    @router.post("/join", dependencies=[Depends(authorised)])
    def post_join(body: JoinRequest, session: SessionDep) -> dict:
        try:
            meeting, created = create_adhoc(
                session,
                policy,
                body.url.strip(),
                title=body.title,
                organiser_email=body.organiser_email,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {
            "uid": meeting.uid,
            "platform": meeting.platform,
            "status": meeting.status,
            "created": created,
        }

    @router.get("/schedule", dependencies=[Depends(authorised)])
    def get_schedule(session: SessionDep) -> dict:
        rows = session.scalars(
            select(Meeting)
            .where(Meeting.external_key.is_not(None))
            .order_by(Meeting.scheduled_start.desc())
            .limit(200)
        )
        return {
            "meetings": [
                {
                    "key": m.external_key,
                    "uid": m.uid,
                    "title": m.title,
                    "status": m.status,
                    "detail": m.status_detail,
                    "scheduled_start": m.scheduled_start.isoformat() + "Z"
                    if m.scheduled_start
                    else None,
                }
                for m in rows
            ]
        }

    return router


def app_from_env() -> FastAPI:
    return create_app()
