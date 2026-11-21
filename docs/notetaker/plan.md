> **Moved into fathom (2026-11-20).** This plan was written for the AGent
> repo; M0–M7 and the bot container were built there and moved here as the
> Python service in `notetaker/`. Integration with fathom (replaces the parts of
> M5, M6, M9 and M10 that fathom already covers):
>
> 1. fathom's Go worker picks meetings to record from the synced calendar
>    (Meet/Teams links) and starts a bot shortly before each one, up to 3 at once.
>    This replaces the M9 scheduler.
> 2. The notetaker writes each finished meeting into the Recordings folder in
>    the same layout as Fireflies (`metadata.json` + files), so the existing
>    Recordings page lists it.
> 3. Email goes through fathom's Go sender (attendee matching, resend);
>    `meetings.delivery` and its SMTP settings are then removed.
> 4. ElevenLabs and Anthropic keys are stored encrypted in Settings, like the
>    Fireflies key.
> 5. Review (rename speakers, edit notes, audio player) moves into the React
>    Recordings page; the Jinja pages go.
> 6. `notetaker` and `notetaker-bot` services join `docker-compose.prod.yml`,
>    internal only; Postgres replaces SQLite.
>
> **Done 2026-11-20 — steps 1, 2 and 6 (scheduling, Recordings, deployment):**
> worker → `internal/notetaker` sends upcoming Meet meetings every minute
> (`PUT /internal/schedule`, bearer token; co-attendees merged by link + start);
> the notetaker reconciles (add/update/cancel), its bot pool joins due meetings
> (3 slots: own PulseAudio sink and profile copy each), the pipeline's `publish`
> stage writes `<date>_<slug>_nt<uid>/` into the shared `recordings` volume.
> One `notetaker` service (bot image) in `docker-compose.prod.yml`. The
> notetaker still uses SQLite in its own volume; Postgres comes with the review
> UI. Next: email via fathom's sender (3), keys in Settings (4), review UI (5).
>
> **Done 2026-11-21 — step 3 (email through fathom):** after publishing, the
> notetaker calls `POST /internal/notetaker/published` on fathom's server
> (bearer token; Caddy refuses `/internal/*` from outside). fathom emails the
> attendees with the Fireflies email and attachments, writes `.notified` (kept
> across re-publishes) so nobody gets it twice; failures are retried every 10
> minutes for a day. With `MEETINGS_FATHOM_URL` set the notetaker sends no
> email itself. `meetings.delivery` is now unused in fathom and can be removed
> with the old review pages (step 5).

# Meeting Notetaker: Implementation Plan (Stage 1)

Implements Stage 1 of [`meeting-notetaker-spec.md`](meeting-notetaker-spec.md). Branch: `feature/meeting-notetaker`.

## Guiding order

**Build the "uploaded file" path end to end first, then add the bot.**

The upload path (file → chunks → Scribe → transcript → speakers → Claude notes → exports → review → send) covers about 70% of the system. It can be built and tested with no Google or Microsoft accounts. The bot depends on IT creating accounts (spec §11.1 D), so it comes after, and by then everything downstream of the recording already works.

Each milestone ends with: tests green, `ruff` clean, and a commit on the branch.

---

## Conventions (taken from the existing codebase)

| Area | Rule |
|---|---|
| Package | `src/meetings/`, a sibling of `src/monitor/`. `monitor` never imports `meetings`; an import-boundary test enforces this. |
| Shared code | `redact.py` and `timeutil.py` move to `src/common/`. `monitor` keeps working through re-exports, so the existing 107 tests must stay green. |
| Config | Secrets come from env with prefix `MEETINGS_` (pydantic-settings, `__` nesting). Policy goes under a `meetings:` section of `config/policy.yml`, as in spec §10. |
| DB | The same `DATABASE_URL` engine pattern as `monitor/db.py`, but with **its own `Base`** and table prefix `meetings_`. Naive-UTC timestamps (`common.timeutil`). |
| HTTP clients | `httpx` with an injectable client (as in `judge.OpenAICompatibleBackend`). Scribe is called over raw HTTP, so there is no extra vendor SDK. |
| LLM | Anthropic SDK with structured outputs (`output_config.format`) and refusal/max_tokens handling, as in `judge.AnthropicBackend`. Model `claude-sonnet-5-5`. Fail closed: an error is stored as an error. |
| Tests | In-memory SQLite and stubbed backends, with no network. Real API calls only in an opt-in `tests/live/` folder skipped by default. |
| Stages | Each pipeline stage is idempotent, keyed on `(meeting_id, stage)`. One failing stage only costs that stage. |
| CLI | A new entry point `meetings = "meetings.cli:app"` (Typer). |

---

## Target layout

```
src/common/            redact.py, timeutil.py (moved), db.py (engine helper)
src/meetings/
  config.py            Settings (MEETINGS_*) + MeetingsPolicy
  models.py            meetings_* tables (spec §7 + jobs, chunks, speaker_timeline)
  db.py, cli.py
  jobs.py              DB-backed queue: lease, retry with backoff, idempotency keys
  audio/
    ffmpeg.py          normalise, silencedetect, cut (subprocess wrapper)
    chunker.py         pure: silences + duration → chunk plan with 10 s overlap
  asr/
    base.py            Transcriber protocol, AsrSegment, Chunk
    scribe.py          ElevenLabs Scribe client
    stitch.py          pure: chunk results → meeting timeline, overlap dedupe
  speakers/
    match.py           pure: AI labels × platform timeline → names (§5.3)
    link.py            pure: cross-chunk linking of unnamed voices via overlap
  text/
    normalize.py       Persian ی/ک, ZWNJ, Arabic normalisation (for display + WER)
  notes/
    generate.py        Claude: overview, chapters, decisions, action items (cited)
    grounding.py       second pass: drop items their cited segment doesn't support
  exports/
    plain.py           txt, md, srt, vtt, json, action_items.csv
    docx.py            python-docx with RTL/bidi
    pdf.py             HTML → WeasyPrint, embedded fonts
    templates/         jinja2 templates for pdf/share page
  delivery/
    mailer.py          THE ONLY send path: notetaker@ mailbox (SMTP or Graph)
    policy.py          review_first, internal-only, idempotent per recipient+version
  pipeline.py          stage orchestration
  web/                 FastAPI: meetings list, transcript view, rename, review & send
  bot/
    consent.py         pure state machine (§3.4.1)
    runner.py          Playwright + Xvfb + PulseAudio + ffmpeg capture, sampling loop
    adapters/base.py   MeetingAdapter protocol
    adapters/meet.py   Google Meet (selectors in one block)
    adapters/teams.py  Microsoft Teams
  calendar/
    google.py, graph.py   read-only pollers → scheduled joins
  scheduler.py         calendar poll + join scheduling + "notetaker busy"
  cost.py              per-meeting cost record + monthly alert
  retention.py         nightly deletion per policy
tests/meetings/        unit + integration tests (fixtures: audio, Scribe JSON, fake meeting pages)
docker/bot.Dockerfile  Chromium, Xvfb, PulseAudio, ffmpeg, fonts
```

---

## Milestones

### M0: Foundation (size S)
- Move `redact`, `timeutil` → `src/common/`. `monitor` imports them from there, and the existing suite stays green.
- `meetings` package skeleton: `config.py`, `models.py` (all spec §7 tables plus `jobs`, `chunks`, `speaker_timeline`), `db.py`, `cli.py` (`init-db`, `version`).
- Add the `meetings:` section to `config/policy.yml` with spec §10 defaults, and `MEETINGS_*` keys to `.env.example`.
- `pyproject.toml`: add `python-docx`, `weasyprint`, `playwright`. Add a second script entry point.
- **Boundary tests:**
  - `monitor` does not import `meetings`.
  - No module outside `meetings.delivery` imports `smtplib` or calls a mail-send API.
- Done when: `meetings init-db` creates the tables, and all tests pass.

### M1: Upload → transcript (size M)
- `audio/ffmpeg.py`: normalise to 16 kHz mono FLAC plus a 64 kbps Opus copy; run `silencedetect` and parse its output; cut chunks.
- `audio/chunker.py` (pure): target 300 s, cut at the nearest silence, 10 s overlap, minimum and maximum chunk length.
- `asr/scribe.py`:
  - multipart upload with `diarize`, `keyterms` (glossary) and language auto-detect
  - parse words, timestamps, speaker labels and language
  - retry on 429/5xx; idempotency key `(meeting, seq, provider)`
  - zero-retention flag when the account supports it
- `asr/stitch.py` (pure): shift timestamps by the chunk offset; drop duplicate words in each overlap, keeping the copy farther from the chunk edge; mark failed chunks as visible gaps.
- `text/normalize.py`: Persian/Arabic normalisation.
- `jobs.py` and `pipeline.py` stages: `ingest → chunk → transcribe → stitch`.
- CLI: `meetings upload <file> [--title --language-hint]`, `meetings process <id> [--from-stage]`.
- **Tests:** chunk plans from recorded `silencedetect` output; stitching with synthetic overlaps; Scribe parsing from saved response JSON; a failed chunk becomes a gap; re-running a stage changes nothing.
- **Live check** (needs an ElevenLabs key): one 10-minute mixed fa/ar/en recording through the real API.

### M2: Speaker naming (size M)
- `speakers/match.py`:
  - shift for UI lag (default 600 ms)
  - for each AI label, compute overlap share with each participant
  - accept a name only if the share is at least 0.6 and the margin over the next candidate is at least 0.2; otherwise `Unknown speaker`
  - record the `method` and `confidence`
- `speakers/link.py`: link unnamed labels across chunks using the words they share in the overlap, so `Unknown speaker N` stays consistent through the meeting.
- Uploads (no timeline) get labels only, kept consistent across chunks.
- Rename: one call renames a speaker across the whole meeting (`method=manual`).
- Reference clips: built behind `speakers.reference_clips: auto` and **off for Scribe** unless its API supports them. The code path is tested with a stub.
- **Tests:** synthetic timelines covering clean turns, UI lag, overlap, a room tile with several voices, a dial-in caller, and ambiguous cases that must stay unknown.

### M3: Notes with Claude (size M)
- `notes/generate.py`:
  - structured-output schema: overview, chapters with timestamps, decisions, action items (owner, due date only if said aloud, `segment_ids`), open questions, talk-time
  - map-reduce for transcripts over about 40k tokens
  - summary language per policy
- `notes/grounding.py`: a cheap second pass that checks each decision and action item against its cited segments. Unsupported items are dropped and logged.
- Arabic segments below the confidence threshold are never used as sources for action items (spec §4.4.1).
- Redaction from `common.redact` is applied when `llm.redact_pii` is on.
- **Tests:** stub backend; schema validation; grounding drops an invented item; refusal or error is stored as an error, not as empty notes; low-confidence segments are excluded.

### M4: Exports (size M)
- `plain.py`: txt, md, srt, vtt (speaker prefix), json (full structure), `action_items.csv`.
- `docx.py`: speaker colours, `w:bidi`/`w:rtl` on Persian and Arabic paragraphs, optional translation column.
- `pdf.py`: jinja2 HTML → WeasyPrint with embedded **Vazirmatn**, **Noto Naskh Arabic** and **Noto Sans** fonts.
- Consent footer on every export (admitted/allowed by, and when).
- **Tests:** golden files for the text formats; for DOCX and PDF, structural checks (RTL flags set, fonts embedded, text round-trips) on a mixed fa/ar/en fixture. Plus a one-time manual visual check, recorded in the PR.

### M5: Web: review, rename, send (size M)
- FastAPI app `meetings.web`:
  - meeting list and status
  - transcript view with audio player synced to segments, speaker filter and search
  - speaker rename
  - notes editor
  - recipient picker (internal only by default)
  - **Send** button
- Signed, expiring share links (default 30 days).
- No authentication of its own; it sits behind the existing reverse proxy, as the monitor dashboard does.
- **Tests:** TestClient for each route; a share link is rejected after expiry or tampering; external recipients are blocked unless policy allows them.

### M6: Delivery (size S)
- `delivery/mailer.py`: SMTP (port 587, STARTTLS) **or** Graph `sendMail` as `notetaker@` only. Summary inline, attachments per policy.
- `delivery/policy.py`:
  - `review_first` is the default
  - idempotent on `(meeting, recipient, artifact_version)`
  - each send is recorded in the `deliveries` table
- **Tests:** a fake transport; a double send is a no-op; an external recipient is refused under the default policy; failures are recorded and retryable.

> **Checkpoint A:** a demo of the full pipeline on an uploaded recording. This is the right moment to start the §9 evaluation (M11) in parallel, before the bot exists.

### M7: Bot core + Google Meet (size L)
- `bot/consent.py` (pure state machine):
  - `joining → waiting_in_lobby → awaiting_consent → recording → leaving`
  - end states `not_admitted`, `consent_declined`, `stopped_by_attendee`
  - allow/stop words, timeouts, `on_stop: discard`
- `bot/runner.py`:
  - Chromium **headed under Xvfb**, fake camera and microphone (silence), incoming video off
  - PulseAudio null sink → ffmpeg capture
  - **one monotonic clock** shared by the audio start and the speaker-timeline samples, so the §5.3 matching is aligned
  - roster, active speaker and chat sampled every 250 ms; leave conditions; repost the notice when someone joins
  - Chromium started only per job (warm pool)
- `adapters/meet.py`: join as the signed-in account, "Ask to join", chat post/read, roster, active-speaker ring, meeting-ended detection. **All selectors in one block.**
- Browser profile persisted in the `bot-profiles` volume. A detected expired sign-in raises an alert.
- **Tests:**
  - consent state machine: every path
  - adapter against a **local fake Meet page** (static HTML that mimics the DOM states: lobby, admitted, chat messages, speaker highlight, ended)
  - runner integration in the bot container against that page, checking that audio is captured and the timeline is written
- **Manual acceptance:** 3 real Meet calls with the Workspace bot account: admitted, denied, and auto-admitted with `allow`, plus a `stop recording` mid-call.

### M8: Microsoft Teams adapter (size M)
- `adapters/teams.py`: "Continue on this browser", sign in, lobby, chat, roster, active speaker. Handles `teams.microsoft.com`, `teams.live.com`, and meeting ID + passcode.
- **Tests:** a fake Teams page like the one in M7.
- **Manual acceptance:** the same three call types with the M365 bot account, once it is excluded from lobby bypass.

### M9: Scheduler and calendars (size M)
- `calendar/google.py` (`calendar.readonly`, domain-wide delegation) and `calendar/graph.py` (`Calendars.Read`, scoped by application access policy):
  - find events with a Meet or Teams link where the bot is invited, or the organiser has opted in
  - schedule the join 1 minute before the start
- `scheduler.py`:
  - job lease to the bot pool; `bot.pool_size: 3`
  - a 4th meeting at the same time → "notetaker busy" note to the organiser, and a counter
  - ad-hoc `meetings join <url>`
- Sensitive flag set from calendar keywords, the organiser default, or a dashboard tick. Sensitive meetings route to `asr.sensitive_provider`, and are not recorded if that is `null`.
- **Tests:** recorded API responses → expected schedules; pool exhaustion; time zones.

### M10: Docker, operations, cost (size M)
> **Status 2026-11-19 (bot container done early, needed for M7 acceptance):**
> `docker/meetings/Dockerfile` (targets `app`, `bot`), `compose.meetings.yml`
> (`meetings-web`, `meetings-bot` run per meeting), `meetings bot-login` over
> password-protected VNC on 127.0.0.1. Verified in the container: PulseAudio null
> sink with idle-suspend disabled, ffmpeg `-flush_packets 1`, headed Chromium
> under Xvfb; `tests/meetings/test_bot_container.py` checks real call audio
> reaches the recording and the speaker timeline lines up with it (±450 ms).
> `shm_size` is 1 GB inside a 2 GB memory limit. Still to do: scheduler, worker,
> Postgres, seccomp, cost/retention/alerts.
- `docker/bot.Dockerfile`: Chromium (Playwright), Xvfb, PulseAudio, ffmpeg, fonts, non-root user, Chromium seccomp profile, `shm_size: 2gb`.
- Main image: add ffmpeg and the WeasyPrint system libraries.
- Compose services (as in spec §11.1 B):
  - `meetings-web` (port 8001, localhost)
  - `meetings-scheduler`
  - `meetings-worker` (CPU limit 1)
  - `meetings-bot` × 3
  - Postgres **required** here, because of concurrent writers
- `cost.py`: per-meeting cost (Scribe minutes × rate, plus LLM tokens from `usage`); `budget.monthly_usd_alert`.
- `retention.py`: nightly purge per `retention_days`. Logs never contain transcript text.
- Health checks and alerts: disk, failing chunk uploads, expired bot sign-in, failed deliveries.
- README section and `.env.example` for all `MEETINGS_*` keys.

### M11: Evaluation and pilot gate (size M, can run in parallel from Checkpoint A)
- `meetings eval` command:
  - WER/CER with Arabic and Persian normalisation (alef/hamza → ا, ة→ه, ى→ي, diacritics removed)
  - language-ID accuracy
  - speaker-attribution accuracy
  - action-item precision/recall against a human list
  - turnaround time
- Eval set as in spec §9: the four primary dialects (Omani incl. Dhofari, Emirati, Saudi Najdi/Hijazi/Eastern, Qatari), at least 45 minutes each; Persian; English; mixed.
- **Pilot gate:** every §9 target met, especially ≤ 30% WER on each primary dialect and zero hallucinated summary items.

---

## Dependency graph

```
M0 ─► M1 ─► M2 ─► M3 ─► M4 ─► M5 ─► M6 ─► Checkpoint A ─► M7 ─► M8 ─► M9 ─► M10 ─► Pilot
                                              └────────────► M11 (eval, in parallel) ──┘
```

M4 and M5 can overlap. M7 can start on its pure parts (consent state machine, fake pages) any time after M0.

---

## External prerequisites (blockers, by milestone)

| Needed for | What | Who |
|---|---|---|
| M1 live check | ElevenLabs API key (business plan); confirm the zero-retention option and data region | You |
| M3 | Anthropic API key | You |
| M6 | `notetaker@` mailbox: SMTP credentials **or** an Entra app with `Mail.Send` limited to that mailbox | IT |
| M7 | Google Workspace bot account `notetaker@`, a 2-step-verification approach for the server's IP, Meet enabled | IT |
| M8 | Licensed M365 bot account, **excluded from lobby bypass**, Conditional Access rule for the server's IP | IT |
| M9 | Google domain-wide delegation (`calendar.readonly`); Entra `Calendars.Read` with an application access policy | IT |
| M10 | VM 4 vCPU / 8 GB / 100 GB, Docker, firewall rules from spec §11.1 C (including UDP for Meet and Teams) | IT |
| M11 | Consented recordings per dialect, plus native speakers to write reference transcripts | Lab staff |
| Pilot | Legal sign-off on the consent model (spec §13 Q3); decision on Scribe vs Azure for clinical audio (Q5a) | Management / legal |

**Ask for these now.** The IT items for M7–M9 are the most likely to hold up the schedule.

---

## Main risks

| Risk | Mitigation |
|---|---|
| Meet or Teams web UI changes break the bot | Selectors kept in one block per adapter; a daily synthetic join against a test meeting that alerts on failure; fake-page tests document the expected DOM |
| Bot sign-in expires (MFA) | Persistent profile, an expired-session alert, a documented one-step re-login, and the IP-based Conditional Access rule |
| Audio and speaker timeline drift apart | One monotonic clock for both; the UI-lag offset is calibrated in M7 acceptance |
| Scribe quality on Omani/Qatari dialects | The M11 gate. If it fails, the provider is swapped in config (Azure/Gemini) with no code change, since the `Transcriber` protocol is shared |
| RTL rendering bugs in PDF/DOCX | WeasyPrint (HarfBuzz shaping), embedded fonts, golden fixtures, and a manual visual check |
| Clinical audio sent to a non-approved provider | The `sensitive` flag routes to `sensitive_provider`; `null` means not recorded; tested in M9 |
| Cost creep from optional extras | The cost record per meeting and the budget alert; extras are paused first at the cap |

---

## Definition of done (Stage 1)

1. An invited bot joins a real Meet **and** a real Teams meeting, follows the consent model exactly, and records.
2. Within 15 minutes of the meeting ending, the organiser can review a named-speaker transcript, notes, and every §6.2 export.
3. After approval, internal attendees receive the email. A second click does not send it twice.
4. All §9 pilot targets are met on the evaluation set.
5. `monitor` is unchanged in behaviour: its 107 tests pass, and the boundary tests prove the two packages stay separate.
