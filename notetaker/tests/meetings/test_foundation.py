"""M0: package boundaries, configuration and schema."""

from __future__ import annotations

import ast
from pathlib import Path

from meetings.config import MeetingsPolicy
from meetings.models import Base, Meeting

SRC = Path(__file__).resolve().parents[2] / "src"
POLICY_FILE = Path(__file__).resolve().parents[2] / "config" / "policy.yml"

# Anything that can put a message on the wire to a person.
_SEND_MODULES = {"smtplib", "aiosmtplib"}
_SEND_NAMES = {"sendMail", "send_message", "sendmail"}


def _python_files(root: Path):
    return sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts)


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_common_does_not_import_meetings():
    for path in _python_files(SRC / "common"):
        for module in _imported_modules(path):
            assert not module.startswith("meetings"), (path, module)


def test_only_delivery_can_send():
    """The single send path in the repository is meetings.delivery (spec §2)."""
    allowed = SRC / "meetings" / "delivery"
    offenders = []
    for path in _python_files(SRC):
        if allowed in path.parents:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import | ast.ImportFrom):
                mods = (
                    [a.name for a in node.names]
                    if isinstance(node, ast.Import)
                    else [node.module or ""]
                )
                if any(m.split(".")[0] in _SEND_MODULES for m in mods):
                    offenders.append(f"{path.relative_to(SRC)}: imports a mail module")
            elif isinstance(node, ast.Attribute) and node.attr in _SEND_NAMES:
                offenders.append(f"{path.relative_to(SRC)}: calls .{node.attr}")
    assert offenders == [], offenders


def test_policy_file_meetings_section_loads_and_matches_spec():
    policy = MeetingsPolicy.load(POLICY_FILE)
    assert policy.platforms == ["google_meet", "teams", "zoom"]
    assert policy.asr.provider == "elevenlabs_scribe"
    assert policy.consent.require_admission is True
    assert policy.consent.on_stop == "keep_until_stop"
    assert policy.chunking.target_seconds == 300
    assert policy.chunking.overlap_seconds == 10
    assert policy.arabic.primary_dialects == ["ar-OM", "ar-AE", "ar-SA", "ar-QA"]
    assert policy.delivery.mode == "review_first"
    assert policy.delivery.allow_external_recipients is False
    # In-meeting chat notices are disabled in policy.yml: the bot posts no message.
    assert policy.consent_message == {}
    assert policy.recording_message == {}


def test_missing_policy_file_gives_safe_defaults(tmp_path):
    policy = MeetingsPolicy.load(tmp_path / "nope.yml")
    assert policy.delivery.mode == "review_first"
    assert policy.consent.require_admission is True


def test_tables_are_prefixed():
    # fathom's Go migrations own every other table in the shared Postgres.
    assert all(name.startswith("meetings_") for name in Base.metadata.tables)


def test_meeting_gets_unguessable_uid(msession):
    meeting = Meeting(platform="upload", title="t")
    msession.add(meeting)
    msession.commit()
    assert len(meeting.uid) == 32
    assert meeting.status == "scheduled"
