"""Configuration for the meetings service: secrets from env, policy from YAML.

Credentials come from ``MEETINGS_*`` environment variables (``__`` for
nesting). Decisions the lab makes — consent wording, languages, chunk size,
delivery rules — live under the ``meetings:`` key of ``config/policy.yml`` so
they are reviewed in a diff.
"""

from __future__ import annotations

import functools
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Platform = Literal["google_meet", "teams", "zoom", "upload"]
Language = Literal["fa", "en", "ar"]


# --------------------------------------------------------------------------
# Environment / secrets
# --------------------------------------------------------------------------
class ScribeSettings(BaseModel):
    api_key: str = ""
    base_url: str = "https://api.elevenlabs.io"
    timeout_seconds: float = 300.0
    max_retries: int = 3


class AzureSpeechSettings(BaseModel):
    """Only for meetings flagged sensitive, until Scribe is approved for them."""

    key: str = ""
    region: str = "uaenorth"


class AnthropicSettings(BaseModel):
    api_key: str = ""
    timeout_seconds: float = 300.0
    max_retries: int = 2


class SmtpSettings(BaseModel):
    """The notetaker@ mailbox. The only send credential in the repository."""

    host: str = ""
    port: int = 587
    username: str = ""
    password: str = ""
    from_address: str = ""
    starttls: bool = True


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MEETINGS_",
        env_nested_delimiter="__",
        env_file=".env",
        extra="ignore",
    )

    env: str = "development"
    database_url: str = "sqlite:///./data/meetings.db"
    policy_file: Path = Path("config/policy.yml")
    # Recordings, chunks and exports. Must be on an encrypted disk (spec §8).
    media_dir: Path = Path("data/meetings")
    # Signs share links. Required before the web app will issue any.
    share_link_secret: str = ""
    # Signed-in browser profiles for the bot accounts (keep as private as passwords).
    bot_profiles_dir: Path = Path("./data/bot-profiles")
    # Headed under Xvfb in production (Teams/Meet treat headless browsers worse).
    bot_headless: bool = False
    pulse_sink: str = "notetaker_sink"
    # Header the reverse proxy sets to the signed-in user's email (review/send audit).
    reviewer_header: str = "X-Forwarded-Email"
    base_url: str = "http://127.0.0.1:8001"
    # Path the review UI is mounted under by fathom's reverse proxy (e.g.
    # "/notetaker"). Empty when served at the root. Links in the pages use it,
    # and fathom strips it before forwarding so the routes stay at the root.
    ui_prefix: str = ""
    # fathom ↔ notetaker. fathom's worker sends the schedule with this bearer
    # token; empty disables the internal API. At least 32 characters.
    internal_token: str = ""
    # fathom's Recordings folder (shared volume). Finished meetings are published
    # there in the same layout as Fireflies downloads. Unset: not published.
    recordings_dir: Path | None = None
    # fathom's server, called (bearer internal_token) when a meeting is
    # published so fathom emails the notes. When set, fathom does all email.
    fathom_url: str = ""
    # Run the bot pool in this process (only in the bot image).
    bot_pool: bool = False

    scribe: ScribeSettings = Field(default_factory=ScribeSettings)
    azure_speech: AzureSpeechSettings = Field(default_factory=AzureSpeechSettings)
    anthropic: AnthropicSettings = Field(default_factory=AnthropicSettings)
    smtp: SmtpSettings = Field(default_factory=SmtpSettings)


# --------------------------------------------------------------------------
# Policy (spec §10)
# --------------------------------------------------------------------------
class ConsentPolicy(BaseModel):
    # The bot never records from outside a meeting: being let in is required.
    require_admission: Literal[True] = True
    # Decision 2026-11-21: being in the meeting is enough, even when the platform
    # let the bot in without a click. True brings back the "reply allow" step.
    require_chat_allow_if_auto_admitted: bool = False
    consent_wait_minutes: float = 5
    allow_words: list[str] = Field(
        default_factory=lambda: ["allow", "yes record", "اجازه", "موافقم", "موافق", "سماح"]
    )
    stop_words: list[str] = Field(
        default_factory=lambda: ["stop recording", "no", "توقف", "ضبط نکن", "أوقف"]
    )
    # Decision 2026-11-21 (owner): a stop keeps what was recorded before it and
    # still produces the transcript and notes; nothing after the stop is recorded.
    on_stop: Literal["discard", "keep_until_stop"] = "keep_until_stop"
    renotice_on_join: bool = True


class ArabicPolicy(BaseModel):
    expected: Literal["khaliji", "msa", "mixed"] = "khaliji"
    default_locale: str = "ar-OM"
    primary_dialects: list[str] = Field(
        default_factory=lambda: ["ar-OM", "ar-AE", "ar-SA", "ar-QA"]
    )
    secondary_dialects: list[str] = Field(default_factory=lambda: ["ar-KW", "ar-BH"])
    locale_routing: bool = True
    review_threshold: float = 0.55
    msa_track: bool = False


class ChunkingPolicy(BaseModel):
    target_seconds: int = 300
    overlap_seconds: int = 10
    send_mode: Literal["after_meeting", "rolling"] = "after_meeting"
    parallel_uploads: int = 4
    # How far either side of the target a cut may move to find a silence.
    search_window_seconds: int = 45
    min_silence_seconds: float = 0.4

    @field_validator("overlap_seconds")
    @classmethod
    def _overlap_smaller_than_chunk(cls, value: int, info) -> int:
        target = info.data.get("target_seconds", 300)
        if value * 4 > target:
            raise ValueError("overlap_seconds must be well under target_seconds")
        return value


class AsrPolicy(BaseModel):
    provider: Literal["elevenlabs_scribe", "azure_speech", "gemini", "openai"] = "elevenlabs_scribe"
    # The exact model id is confirmed in the M1 live check against the API.
    model: str = "scribe_v3"
    diarize: bool = True
    keyterms: Literal["glossary", "none"] = "glossary"
    language: str = "auto"
    # None means: meetings flagged sensitive are not recorded at all.
    sensitive_provider: Literal["elevenlabs_scribe", "azure_speech", "gemini", "openai"] | None = (
        "azure_speech"
    )
    sensitive_region: str = "uaenorth"
    sensitive_keywords: list[str] = Field(
        default_factory=lambda: ["patient", "clinical", "case review", "بیمار", "مریض", "مريض"]
    )
    no_retention: bool = True
    # Don't spend transcription credits on silence. Before a chunk is sent to the
    # ASR provider its peak level is measured; a chunk whose loudest moment stays
    # below ``voice_floor_db`` dBFS holds no speech, so it is kept (empty) without
    # an API call. A meeting whose every chunk is silent ends as ``no_speech``
    # rather than failing downstream on an empty transcript.
    skip_silent_chunks: bool = True
    voice_floor_db: float = -45.0


class SpeakerPolicy(BaseModel):
    # streams: who spoke from which device (per-stream level log), falling back
    # to tile highlights when there is no log or no device could be named.
    source: Literal["streams", "platform_timeline", "none"] = "streams"
    stream_min_level: float = 0.01  # Meet's audio level (0..1) that counts as speech
    stream_lag_ms: int = 0  # levels arrive with the audio, no UI delay
    ui_speaker_lag_ms: int = 600
    min_overlap_share: float = 0.6
    min_margin: float = 0.2
    reference_clips: Literal["auto", "off"] = "auto"
    llm_suggestions: bool = True


class LlmPolicy(BaseModel):
    provider: Literal["anthropic", "disabled"] = "anthropic"
    model: str = "claude-sonnet-5-5"
    effort: Literal["low", "medium", "high"] = "medium"
    # The cheap second pass that drops notes items their cited lines don't support.
    grounding_model: str = "claude-haiku-5-5"
    redact_pii: bool = True
    max_output_tokens: int = 16000
    # Transcripts longer than this (characters) are summarised in parts, then merged.
    map_reduce_chars: int = 120_000


class DeliveryPolicy(BaseModel):
    mode: Literal["review_first", "auto_internal_only", "auto_all"] = "review_first"
    allow_external_recipients: bool = False
    internal_domains: list[str] = Field(default_factory=list)
    attachments: list[str] = Field(default_factory=lambda: ["summary.pdf", "transcript.docx"])
    # Attachments above this total are left out; the email links the share page instead.
    max_attachment_mb: int = 15
    share_link_ttl_days: int = 30


class RetentionPolicy(BaseModel):
    media: int = 90
    transcript: int = 365
    deliveries: int = 730


class LimitsPolicy(BaseModel):
    max_meeting_minutes: float = 240
    lobby_timeout_minutes: float = 10
    alone_timeout_minutes: float = 2
    # Beyond the meeting's own length (from the calendar, or assumed_length when
    # there is none) the bot keeps recording this much longer before it leaves,
    # so a standing room nobody closes does not hold it for max_meeting_minutes.
    # The effective cap is min(max_meeting_minutes, length + this).
    overrun_grace_minutes: float = 30


class BudgetPolicy(BaseModel):
    monthly_usd_alert: float = 50.0
    monthly_usd_hard_cap: float | None = None
    # List prices used for the per-meeting cost record (spec §11.2).
    asr_usd_per_hour: float = 0.25
    llm_usd_per_mtok_in: float = 2.0
    llm_usd_per_mtok_out: float = 10.0


class BotPolicy(BaseModel):
    pool_size: int = 3
    # Join this long before the scheduled start (the host may open early).
    join_lead_minutes: float = 2
    # With no end time from the calendar, stop trying to join after this.
    assumed_length_minutes: float = 60
    # Also record each incoming WebRTC audio stream on its own (bot/streams.py),
    # so voices can be tied to the device they came from.
    record_streams: bool = True


class MeetingsPolicy(BaseModel):
    platforms: list[Platform] = Field(default_factory=lambda: ["google_meet", "teams", "zoom"])
    accounts: dict[str, str] = Field(default_factory=dict)
    calendars: list[Literal["google", "microsoft"]] = Field(
        default_factory=lambda: ["google", "microsoft"]
    )
    auto_join: Literal["invited_only", "all_internal_meetings", "manual"] = "invited_only"
    bot_display_name: str = "Lab Notetaker (recording)"
    # Other meeting bots (Fireflies, Otter, …) are company, not people. When the
    # only other participants are notetakers/AI agents whose name contains one of
    # these, the bot treats itself as alone: it won't sit in, or record, a room
    # that holds no real attendee. Matched case-insensitively as a substring.
    notetaker_aliases: list[str] = Field(
        default_factory=lambda: [
            "notetaker", "note taker", "note-taker", "ai notetaker", "meeting notes",
            "fireflies", "otter", "read ai", "readai", "fathom", "fellow", "tldv",
            "tl;dv", "sembly", "avoma", "grain", "notta", "krisp", "circleback",
            "spinach", "fireflies.ai", "ai assistant", "copilot", "ai companion",
        ]
    )
    consent: ConsentPolicy = Field(default_factory=ConsentPolicy)
    consent_message: dict[str, str] = Field(default_factory=dict)
    # Posted when recording starts (and to late joiners) and when it stops.
    recording_message: dict[str, str] = Field(
        default_factory=lambda: {
            "en": "Lab Notetaker is recording this meeting.",
        }
    )
    stopped_message: dict[str, str] = Field(
        default_factory=lambda: {
            "en": "Recording stopped. Lab Notetaker is leaving.",
        }
    )
    record_video: bool = False
    languages: list[Language] = Field(default_factory=lambda: ["fa", "en", "ar"])
    arabic: ArabicPolicy = Field(default_factory=ArabicPolicy)
    summary_language: Literal["meeting_primary", "en", "fa", "ar", "per_recipient"] = (
        "meeting_primary"
    )
    translations: list[Language] = Field(default_factory=list)
    glossary: list[str] = Field(default_factory=list)
    chunking: ChunkingPolicy = Field(default_factory=ChunkingPolicy)
    asr: AsrPolicy = Field(default_factory=AsrPolicy)
    speakers: SpeakerPolicy = Field(default_factory=SpeakerPolicy)
    llm: LlmPolicy = Field(default_factory=LlmPolicy)
    delivery: DeliveryPolicy = Field(default_factory=DeliveryPolicy)
    retention_days: RetentionPolicy = Field(default_factory=RetentionPolicy)
    limits: LimitsPolicy = Field(default_factory=LimitsPolicy)
    budget: BudgetPolicy = Field(default_factory=BudgetPolicy)
    bot: BotPolicy = Field(default_factory=BotPolicy)

    @field_validator("translations", "glossary", mode="before")
    @classmethod
    def _drop_nulls(cls, value: list | None) -> list:
        # A fully commented-out YAML list parses as None.
        return value or []

    @classmethod
    def load(cls, path: Path | str) -> MeetingsPolicy:
        """Read the ``meetings:`` section of the shared policy file."""
        path = Path(path)
        if not path.exists():
            return cls()
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return cls.model_validate(raw.get("meetings") or {})


@functools.lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


@functools.lru_cache(maxsize=1)
def get_policy() -> MeetingsPolicy:
    return MeetingsPolicy.load(get_settings().policy_file)


def reset_config_cache() -> None:
    get_settings.cache_clear()
    get_policy.cache_clear()
