"""Notes generation, validation, grounding and storage (M3)."""

from __future__ import annotations

import types

import pytest
from sqlalchemy import select

from meetings.models import Meeting, Notes, Segment, SpeakerTrack
from meetings.notes.generate import Line, generate_notes, validate
from meetings.notes.grounding import ground
from meetings.notes.llm import AnthropicNotesBackend, NotesUnavailable
from meetings.notes.service import create_notes
from tests.meetings.conftest import FakeNotesBackend

LINES = [
    Line(1, 0, "Ahmed", "fa", "نتیجه CBC امروز آماده می‌شود"),
    Line(2, 5000, "Dr. Sara", "en", "OK, Ahmed will call the clinic on 050 123 4567 tomorrow"),
    Line(3, 9000, "Fatma", "ar", "زين، بنرسل الفاتورة", low_confidence=True),
]

NOTES = {
    "overview": "Results and follow-up.",
    "chapters": [
        {"title": "Results", "start_segment_id": 1, "summary": "CBC today."},
        {"title": "Ghost", "start_segment_id": 99, "summary": "x"},
    ],
    "decisions": [
        {"text": "CBC released today", "segment_ids": [1]},
        {"text": "Invoice will be sent", "segment_ids": [3]},
        {"text": "Invented", "segment_ids": [42]},
    ],
    "action_items": [
        {
            "task": "Call the clinic on [PHONE_1]",
            "owner": "Ahmed",
            "due": "tomorrow",
            "segment_ids": [2],
        },
        {"task": "Book courier", "owner": "Mr. Nobody", "due": "", "segment_ids": [2, 77]},
    ],
    "open_questions": [],
}


def test_validate_enforces_rules_in_code():
    import copy

    content, dropped = validate(copy.deepcopy(NOTES), LINES)
    assert [d["text"] for d in content["decisions"]] == ["CBC released today"]
    reasons = sorted(d["reason"] for d in dropped)
    assert reasons == ["cites no existing line", "only low-confidence lines as source"]
    owners = [a["owner"] for a in content["action_items"]]
    assert owners == ["Ahmed", ""]  # unknown owner → unassigned
    assert content["action_items"][1]["segment_ids"] == [2]  # nonexistent citation removed
    assert [c["title"] for c in content["chapters"]] == ["Results"]


def test_prompt_is_numbered_redacted_and_language_set(mpolicy):
    backend = FakeNotesBackend(NOTES)
    result = generate_notes(LINES, backend, mpolicy, language="fa")
    request = backend.requests[0]
    assert "[2] 00:00:05 Dr. Sara (en)" in request["prompt"]
    assert "LOW-CONFIDENCE" in request["prompt"]
    assert "050 123 4567" not in request["prompt"]  # redacted before leaving
    assert "Persian" in request["system"]
    assert request["model"] == "claude-sonnet-5-5"
    # …and restored in the notes, which only go to people who were there
    assert result.content["action_items"][0]["task"] == "Call the clinic on 050 123 4567"


def test_long_transcript_is_summarised_in_parts_then_merged(mpolicy):
    mpolicy.llm.map_reduce_chars = 80
    backend = FakeNotesBackend(NOTES)
    generate_notes(LINES, backend, mpolicy, language="en")
    assert len(backend.requests) == 4  # 3 parts + 1 merge
    assert "part 1 of 3" in backend.requests[0]["prompt"]
    assert "Merge these partial notes" in backend.requests[-1]["prompt"]


def test_empty_transcript_is_an_error(mpolicy):
    with pytest.raises(NotesUnavailable):
        generate_notes([], FakeNotesBackend(), mpolicy, language="en")


def test_grounding_drops_unsupported_items():
    content = {
        "decisions": [{"text": "A", "segment_ids": [1]}, {"text": "B", "segment_ids": [2]}],
        "action_items": [{"task": "C", "owner": "Ahmed", "due": "", "segment_ids": [2]}],
        "open_questions": [],
    }
    backend = FakeNotesBackend(verdicts=[{"index": 1, "supported": False, "reason": "not said"}])
    content, dropped, *_rest, checked = ground(content, LINES, backend, model="claude-haiku-5-5")
    assert [d["text"] for d in content["decisions"]] == ["A"]
    assert len(content["action_items"]) == 1
    assert dropped[0]["item"]["text"] == "B" and "not said" in dropped[0]["reason"]
    assert checked is True
    assert backend.requests[0]["model"] == "claude-haiku-5-5"
    assert "owner: Ahmed" in backend.requests[0]["prompt"]


def test_grounding_failure_keeps_notes_but_marks_them_unchecked():
    content = {"decisions": [{"text": "A", "segment_ids": [1]}]}
    backend = FakeNotesBackend(fail=lambda model: True)
    content, dropped, *_rest, checked = ground(content, LINES, backend, model="m")
    assert len(content["decisions"]) == 1 and dropped == [] and checked is False


# ------------------------------------------------------------------- storage
@pytest.fixture
def meeting(msession):
    m = Meeting(platform="upload", title="t", primary_language="en")
    msession.add(m)
    msession.flush()
    track = SpeakerTrack(meeting_id=m.id, label="P1", display_name="Ahmed")
    msession.add(track)
    msession.flush()
    msession.add_all(
        [
            Segment(
                meeting_id=m.id,
                start_ms=0,
                end_ms=4000,
                text_verbatim="hello",
                language="en",
                speaker_track_id=track.id,
            ),
            Segment(meeting_id=m.id, start_ms=4000, end_ms=6000, text_verbatim="", is_gap=True),
        ]
    )
    msession.commit()
    return m


def test_create_notes_stores_version_talk_time_and_cost(msession, mpolicy, meeting):
    notes = create_notes(msession, meeting, mpolicy, FakeNotesBackend())
    assert notes.version == 1 and notes.error is None
    assert notes.content["talk_time"] == [{"speaker": "Ahmed", "seconds": 4, "percent": 100.0}]
    assert meeting.cost_usd > 0
    again = create_notes(msession, meeting, mpolicy, FakeNotesBackend())
    assert again.version == 2


def test_llm_failure_is_stored_as_error_not_empty_notes(msession, mpolicy, meeting):
    backend = FakeNotesBackend(fail=lambda model: model == "claude-sonnet-5-5")
    with pytest.raises(NotesUnavailable):
        create_notes(msession, meeting, mpolicy, backend)
    row = msession.scalar(select(Notes))
    assert row.error == "boom" and row.content == {}


# -------------------------------------------------------- anthropic backend
class _FakeMessages:
    def __init__(self, response):
        self.response = response
        self.kwargs = None

    def create(self, **kwargs):
        self.kwargs = kwargs
        return self.response


def _response(stop_reason="end_turn", text='{"overview": "x"}'):
    return types.SimpleNamespace(
        stop_reason=stop_reason,
        content=[types.SimpleNamespace(type="text", text=text)],
        usage=types.SimpleNamespace(input_tokens=10, output_tokens=5),
        model="claude-sonnet-5-5",
    )


def _backend(response):
    from meetings.config import AnthropicSettings

    backend = AnthropicNotesBackend(AnthropicSettings(api_key="k"))
    plain, beta = _FakeMessages(response), _FakeMessages(response)
    backend._client = types.SimpleNamespace(
        messages=plain, beta=types.SimpleNamespace(messages=beta)
    )
    return backend, plain, beta


def _call(backend, model="claude-sonnet-5-5"):
    return backend.complete(
        model=model,
        system="s",
        prompt="p",
        schema={"type": "object"},
        max_tokens=100,
        effort="medium",
    )


def test_sonnet_uses_server_side_refusal_fallback_and_structured_output():
    backend, plain, beta = _backend(_response())
    reply = _call(backend)
    assert reply.data == {"overview": "x"} and reply.input_tokens == 10
    assert plain.kwargs is None
    assert beta.kwargs["fallbacks"] == "default"
    assert beta.kwargs["betas"] == ["server-side-fallback-2026-07-01"]
    assert beta.kwargs["output_config"]["format"]["type"] == "json_schema"


def test_haiku_uses_plain_endpoint():
    backend, plain, beta = _backend(_response())
    _call(backend, model="claude-haiku-5-5")
    assert plain.kwargs is not None and beta.kwargs is None


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (_response(stop_reason="refusal"), "declined"),
        (_response(stop_reason="max_tokens"), "truncated"),
        (_response(text="not json"), "malformed"),
    ],
)
def test_bad_replies_raise(response, message):
    backend, *_ = _backend(response)
    with pytest.raises(NotesUnavailable, match=message):
        _call(backend)
