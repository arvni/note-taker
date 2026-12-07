"""Review and share pages (M5)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from meetings.models import Artifact, Delivery, Meeting, Notes, SpeakerTrack
from meetings.sharing import make_token
from meetings.web.app import create_app, parse_notes_form
from tests.meetings.conftest import SECRET

SAME = {"origin": "http://testserver"}
MEET = "https://meet.google.com/abc-defg-hij"


@pytest.fixture
def client(mengine, msession, mpolicy, msettings, processed, mailer):
    factory = sessionmaker(bind=mengine, expire_on_commit=False, future=True)
    app = create_app(
        settings=msettings, policy=mpolicy, session_factory=factory, mailer_factory=lambda: mailer
    )
    return TestClient(app)


def _latest(msession, model, meeting):
    msession.expire_all()
    return msession.scalar(select(func.max(model.version)).where(model.meeting_id == meeting.id))


def test_health_and_index(client, processed):
    assert client.get("/health").json()["ok"] is True
    page = client.get("/").text
    assert f"/meetings/{processed.uid}" in page and "Lab ops" in page


def test_review_page(client, processed):
    page = client.get(f"/meetings/{processed.uid}").text
    assert 'dir="rtl" lang="ar"' in page and "seg low" in page
    assert 'name="label" value="U1"' in page
    assert 'value="ahmed@lab.test" checked' in page
    assert "guest@clinic.example" in page and "blocked by policy" in page
    assert 'name="approved_by"' in page  # no proxy header → approver typed in
    assert "notetaker admitted by Dr. Sara" in page


def test_unknown_or_malformed_meeting_is_404(client):
    assert client.get("/meetings/" + "0" * 32).status_code == 404
    assert client.get("/meetings/..%2F..%2Fetc").status_code == 404


def test_rename_updates_owner_and_exports(client, msession, processed):
    response = client.post(
        f"/meetings/{processed.uid}/speakers",
        data={"label": "U1", "name": "Fatma"},
        headers=SAME,
        follow_redirects=False,
    )
    assert response.status_code == 303 and "Renamed%20to%20Fatma" in response.headers["location"]
    assert _latest(msession, Notes, processed) == 2
    assert _latest(msession, Artifact, processed) == 2
    notes = msession.scalar(select(Notes).where(Notes.version == 2))
    assert notes.content["action_items"][0]["owner"] == "Fatma"
    assert notes.content["talk_time"][0]["speaker"] == "Fatma"
    track = msession.scalar(select(SpeakerTrack).where(SpeakerTrack.label == "U1"))
    assert track.method == "manual"
    assert "Fatma" in client.get(f"/meetings/{processed.uid}").text


def test_rename_unknown_label_reports(client, processed):
    response = client.post(
        f"/meetings/{processed.uid}/speakers", data={"label": "U9", "name": "x"}, headers=SAME
    )
    assert "Not renamed" in response.text


def test_edit_notes(client, msession, processed):
    data = {
        "overview": "  Edited   overview ",
        "decision_0_text": "Release CBC today",
        "decision_0_ids": "1",
        "decision_new_text": "Hire a courier",
        "action_0_task": "Send invoice",
        "action_0_owner": "Ahmed",
        "action_0_due": "Thursday",
        "action_0_ids": "2",
        "action_0_delete": "1",
        "action_new_task": "Call clinic",
        "action_new_owner": "",
        "action_new_due": "",
        "question_new_text": "",
    }
    client.post(f"/meetings/{processed.uid}/notes", data=data, headers=SAME)
    msession.expire_all()
    notes = msession.scalar(select(Notes).order_by(Notes.version.desc()))
    assert notes.version == 2 and notes.edited_by_human
    assert notes.content["overview"] == "Edited overview"
    assert [d["text"] for d in notes.content["decisions"]] == [
        "Release CBC today",
        "Hire a courier",
    ]
    assert notes.content["decisions"][0]["segment_ids"] == [1]
    assert [a["task"] for a in notes.content["action_items"]] == ["Call clinic"]
    assert notes.content["open_questions"] == []
    assert notes.content["talk_time"]  # kept


def test_parse_notes_form_orders_rows():
    parsed = parse_notes_form(
        {"decision_10_text": "b", "decision_2_text": "a", "decision_new_text": "c", "x": "y"}
    )
    assert [d["text"] for d in parsed["decisions"]] == ["a", "b", "c"]


def test_send_internal(client, msession, processed, mailer):
    response = client.post(
        f"/meetings/{processed.uid}/send",
        data={"to": ["ahmed@lab.test", "sara@lab.test"], "extra": "", "approved_by": "x@lab.test"},
        headers={**SAME, "X-Forwarded-Email": "sara@lab.test"},
    )
    assert "sent to 2" in response.text
    assert sorted(m["To"] for m in mailer.sent) == ["ahmed@lab.test", "sara@lab.test"]
    approvers = {d.approved_by for d in msession.scalars(select(Delivery))}
    assert approvers == {"sara@lab.test"}  # proxy header wins over the typed field
    again = client.post(
        f"/meetings/{processed.uid}/send",
        data={"to": "ahmed@lab.test", "approved_by": "x@lab.test"},
        headers=SAME,
    )
    assert "already sent to 1" in again.text and len(mailer.sent) == 2


def test_send_refuses_external_and_needs_approver(client, processed, mailer):
    response = client.post(
        f"/meetings/{processed.uid}/send",
        data={"extra": "guest@clinic.example", "approve_external": "yes",
              "approved_by": "s@lab.test"},
        headers=SAME,
    )  # fmt: skip
    assert "external recipients are off in policy" in response.text and mailer.sent == []
    response = client.post(
        f"/meetings/{processed.uid}/send", data={"to": "ahmed@lab.test"}, headers=SAME
    )
    assert "enter your email as the approver" in response.text and mailer.sent == []


def test_cross_site_post_is_refused(client, processed, mailer):
    response = client.post(
        f"/meetings/{processed.uid}/send",
        data={"to": "ahmed@lab.test", "approved_by": "s@lab.test"},
        headers={"origin": "https://evil.example"},
    )
    assert response.status_code == 403 and mailer.sent == []
    response = client.post(
        f"/meetings/{processed.uid}/speakers",
        data={"label": "U1", "name": "x"},
        headers={"referer": "https://evil.example/page"},
    )
    assert response.status_code == 403
    allowed = client.post(
        f"/meetings/{processed.uid}/speakers",
        data={"label": "U1", "name": "x"},
        headers={"origin": "https://notes.lab.test"},  # the configured base_url
    )
    assert allowed.status_code == 200


def test_files_and_audio(client, processed):
    response = client.get(f"/meetings/{processed.uid}/files/transcript.txt")
    assert response.status_code == 200 and "Ahmed: CBC is ready" in response.text
    assert "Lab%20ops%20-%20transcript.txt" in response.headers["content-disposition"]
    assert client.get(f"/meetings/{processed.uid}/files/..%2Fsecret").status_code == 404
    partial = client.get(f"/meetings/{processed.uid}/audio", headers={"range": "bytes=0-3"})
    assert partial.status_code == 206 and partial.content == b"OggS"


def _scheduled(msession, url=MEET):
    msession.expire_all()
    return msession.scalar(
        select(Meeting).where(Meeting.url == url, Meeting.status == "scheduled")
    )


def test_index_shows_a_join_box(client):
    page = client.get("/").text
    assert "Send the notetaker into a meeting" in page and 'action="/meetings/join"' in page


def test_request_to_join_schedules_an_adhoc_meeting(client, msession):
    response = client.post(
        "/meetings/join",
        data={"url": MEET, "title": "Ad-hoc sync"},
        headers=SAME,
        follow_redirects=False,
    )
    assert response.status_code == 303 and "/meetings/" in response.headers["location"]
    meeting = _scheduled(msession)
    # scheduled now, no external_key (so reconcile never cancels it), picked up by the pool
    assert meeting is not None and meeting.platform == "google_meet"
    assert meeting.title == "Ad-hoc sync" and meeting.external_key is None
    assert meeting.scheduled_start is not None


def test_request_to_join_rejects_a_non_meeting_link(client, msession):
    response = client.post(
        "/meetings/join", data={"url": "https://example.com/not-a-meeting"}, headers=SAME
    )
    assert "Not joined" in response.text
    assert _scheduled(msession, "https://example.com/not-a-meeting") is None


def _count_active(msession, url=MEET):
    msession.expire_all()
    return len(
        msession.scalars(
            select(Meeting).where(Meeting.url == url, Meeting.status == "scheduled")
        ).all()
    )


def test_repeated_join_clicks_do_not_pile_up_duplicates(client, msession):
    # Two clicks on the same link must not create two scheduled rows (or two bots).
    for _ in range(2):
        client.post("/meetings/join", data={"url": MEET}, headers=SAME)
    assert _count_active(msession) == 1


def test_rejoin_an_active_meeting_reuses_it(client, msession, processed):
    processed.url = MEET  # processed defaults to status "scheduled" (active)
    msession.commit()
    before = _count_active(msession)
    client.post(f"/meetings/{processed.uid}/rejoin", headers=SAME, follow_redirects=False)
    assert _count_active(msession) == before  # no duplicate added


def test_rejoin_a_finished_meeting_schedules_a_fresh_one(client, msession, processed):
    processed.url = MEET
    processed.status = "not_admitted"  # terminal → re-joining makes a new attempt
    msession.commit()
    response = client.post(
        f"/meetings/{processed.uid}/rejoin", headers=SAME, follow_redirects=False
    )
    assert response.status_code == 303
    fresh = msession.scalar(
        select(Meeting).where(Meeting.url == MEET, Meeting.status == "scheduled")
    )
    assert fresh is not None and fresh.uid != processed.uid  # a new row, history kept


def test_rejoin_cross_site_is_refused(client, processed):
    processed.url = MEET
    assert (
        client.post(
            f"/meetings/{processed.uid}/rejoin", headers={"origin": "https://evil.example"}
        ).status_code
        == 403
    )


def test_internal_join_needs_the_token_and_schedules(mengine, mpolicy, msettings, mailer):
    factory = sessionmaker(bind=mengine, expire_on_commit=False, future=True)
    settings = msettings.model_copy(update={"internal_token": "t" * 40})
    app = create_app(
        settings=settings, policy=mpolicy, session_factory=factory, mailer_factory=lambda: mailer
    )
    client = TestClient(app)
    assert client.post("/internal/join", json={"url": MEET}).status_code == 401  # no token
    ok = client.post(
        "/internal/join",
        json={"url": MEET, "title": "From fathom"},
        headers={"authorization": "Bearer " + "t" * 40},
    )
    assert ok.status_code == 200 and ok.json()["platform"] == "google_meet"
    bad = client.post(
        "/internal/join",
        json={"url": "https://example.com/x"},
        headers={"authorization": "Bearer " + "t" * 40},
    )
    assert bad.status_code == 400


def test_share_page_is_read_only(client, processed):
    token = make_token(processed.uid, SECRET, 30)
    response = client.get(f"/share/{token}")
    assert response.status_code == 200
    page = response.text
    assert "Release CBC today" in page and "زين" in page
    assert "<form" not in page and "Send notes" not in page
    assert response.headers["referrer-policy"] == "no-referrer"
    assert client.get(f"/share/{token}/files/summary.docx").status_code == 200
    assert client.get(f"/share/{token}/audio").status_code == 200


def test_share_rejects_tampered_and_expired(client, processed):
    token = make_token(processed.uid, SECRET, 30)
    assert client.get(f"/share/{token[:-1]}x").status_code == 403
    expired = make_token(processed.uid, SECRET, 1, now=0)
    assert client.get(f"/share/{expired}").status_code == 403
    assert client.get(f"/share/{expired}/audio").status_code == 403
    wrong = make_token(processed.uid, "t" * 40, 30)
    assert client.get(f"/share/{wrong}/files/summary.docx").status_code == 403
