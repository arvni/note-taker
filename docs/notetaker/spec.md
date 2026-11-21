# Meeting Notetaker — Specification

Status: **Draft v0.1** · 2026-11-19 · Companion to `ai-communication-monitoring-agent-plan.md`

## 1. Objective

Build an in-house meeting notetaker that does what Fathom and Fireflies do, without depending on them:

1. **Join the meeting itself** as a bot participant ("Lab Notetaker"), from a calendar invite or a pasted link.
2. **Record** the meeting audio, and optionally the video.
3. **Transcribe after the meeting ends.** Stage 1 is *passive / batch*: no live captions during the call.
4. **Recognise who spoke** and attach real names to each part of the transcript.
5. **Handle multilingual meetings** in Persian, English and Arabic, including speakers who switch language mid-sentence.
6. **Produce the same exports** Fathom and Fireflies give attendees: summary, action items, a full transcript in several formats, the recording and a share page. Deliver them to the attendees.

The AI providers (Claude, ChatGPT/OpenAI, Gemini) plug in behind interfaces. No single vendor is hard-wired, which matches how `judge.py` already treats the LLM.

### Non-goals for Stage 1
- Live transcription, live captions or an in-meeting assistant (that is Stage 3).
- Speaking or chatting in the meeting, apart from one consent notice.
- Writing to the LIS, Tally or any CRM.
- Meetings on platforms not listed in §3.

---

## 2. Relationship to comms-monitor: an architectural decision

comms-monitor's founding invariant is *"nothing in this codebase can send"*. A notetaker breaks it in two ways:

- the bot **joins meetings**, which is an active presence in a third-party system, and
- it **emails exports** to attendees, which is outbound communication.

**Decision: build it as a separate service, `meetings`, in the same repo, with its own package, container, DB schema and credentials.**

- Code goes in `src/meetings/`, not `src/monitor/`. `monitor` must not import from `meetings`. A test asserts this, in the same style as `test_api.py` asserting the route table.
- The **only** send path in the whole repo lives in `src/meetings/delivery/`. It uses a dedicated mailbox credential (e.g. `notetaker@lab`). It never touches the LIS, Tally, or the monitored staff mailboxes.
- Shared code (config loading, redaction, the LLM provider abstraction, the DB base) moves to `src/common/` when it is needed twice. It is not copied.
- Later (Stage 3), comms-monitor may *read* meeting outputs, e.g. "a client complaint was raised in a meeting". That is a read in the right direction and does not weaken the invariant.

---

## 3. Joining meetings (no Fathom/Fireflies)

### 3.1 Platforms (decided 2026-11-19)
| Platform | Priority | Stage |
|---|---|---|
| **Google Meet** | primary | Stage 1 |
| **Microsoft Teams** | primary | Stage 1 |
| **Zoom** | optional, only if it turns out to be needed | Stage 2 |

Both Stage 1 platforms use the same browser-bot core (strategy A). Each platform gets its own small **adapter** with the same interface, so adding Zoom later means writing one more adapter, not redesigning anything:

```python
class MeetingAdapter(Protocol):
    platform: str
    def matches(self, url: str) -> bool: ...          # meet.google.com / teams.microsoft.com|teams.live.com / zoom.us
    async def join(self, page, display_name: str) -> JoinResult: ...   # handles lobby / "ask to join"
    async def post_chat(self, page, text: str) -> None: ...            # consent notice
    async def roster(self, page) -> list[Participant]: ...
    async def active_speakers(self, page) -> list[str]: ...           # sampled every 250 ms
    async def chat_messages(self, page) -> list[ChatMessage]: ...     # watches for "stop recording"
    async def has_ended(self, page) -> bool: ...
```

#### Google Meet specifics
- The bot joins as a **signed-in Google Workspace account** (`notetaker@<lab-domain>`), not anonymously. Many Workspace tenants block anonymous guests. A signed-in internal account may be let in automatically; when that happens, Gate 2 of the consent model (§3.4.1) applies before anything is recorded.
- For external meetings it uses "Ask to join", and the host must admit it.
- **Post-meeting fallback (C):** if the meeting was recorded or transcribed by Meet itself, the Google Meet REST API (`conferenceRecords` → recordings/transcripts) can fetch it. This needs read-only Workspace scopes, and it is how we recover a meeting the bot missed.

#### Microsoft Teams specifics
- **Web client join:** the bot opens the join link, chooses "Continue on this browser", and joins either as a **guest with a display name** or signed in as a licensed M365 account (`notetaker@<lab-domain>`).
  - **Signing in is the recommended path.** Tenant policies often turn off anonymous join, and guests usually wait in the lobby.
  - **OPEN QUESTION 1a:** does the lab's M365 tenant allow anonymous join, and can IT give the bot a licensed account that is **excluded from lobby bypass**, so the host's "Admit" click is the consent (§3.4.1)?
- Teams web is stricter about headless browsers than Meet. The bot runs Chromium **headed inside Xvfb** (not `--headless`), with a fake camera and a fake microphone that plays silence.
- **Supported link formats:** `teams.microsoft.com/l/meetup-join/...`, `teams.live.com/meet/...` (Teams free/consumer), and meeting ID + passcode.
- **Post-meeting fallback (C):** Microsoft Graph `onlineMeetings/{id}/recordings` and `/transcripts` fetches Teams' own recording/transcript when the bot could not join. This needs an Azure app registration with read-only `OnlineMeetingRecording.Read.All` / `OnlineMeetingTranscript.Read.All`, plus an application access policy set by IT.
- **Calendar:** Outlook/Exchange invites are read via Graph `calendarView` (read-only `Calendars.Read`). Google Calendar is read via its API. The scheduler supports both, so whichever calendar the invite lands in, the bot sees it.

#### Zoom (Stage 2, optional)
The web-client adapter comes first. The Zoom Meeting SDK (strategy B, per-participant audio) is added only if Zoom becomes a regular platform, because it requires Zoom Marketplace app review.

### 3.2 Capture strategies, in priority order

| # | Strategy | How it works | Pros | Cons |
|---|---|---|---|---|
| **A** | **Browser bot** (primary) | Headless Chromium driven by Playwright joins via the web client as a guest/named user. Audio is captured from a PulseAudio virtual sink with ffmpeg, video from Xvfb (optional). | Works across Meet / Teams / Zoom web. No vendor app approval. Fully self-hosted. | Web UIs change, so selectors need maintenance. Needs admit-from-lobby. One container per concurrent meeting. |
| **B** | **Native SDK** (Zoom) | Zoom Meeting SDK (Linux) gives **per-participant raw audio streams** | Best speaker attribution: one stream = one person | Zoom Marketplace app review. Zoom only. |
| **C** | **Post-meeting fetch** (fallback) | Pull the platform's own cloud recording or transcript afterwards (Google Meet REST API / Drive, Microsoft Graph `onlineMeeting` recordings, Zoom cloud recordings) | No bot in the room. Very robust. | Needs a host account with recording enabled. Not every meeting is recorded. Weaker speaker data. |
| **D** | **Upload** | User uploads an audio/video file, e.g. an in-person meeting recorded on a phone | Covers in-room meetings | No platform speaker data at all |

Stage 1 delivers **A for Google Meet and Teams, + D (upload)**. Stage 2 adds C (Graph / Meet REST fetch) and Zoom (A, then B).

### 3.3 How the bot gets into a meeting
- **Calendar invite:** attendees add `notetaker@<lab-domain>` to the invite. A calendar poller (Google Calendar API / Microsoft Graph, read-only) finds events where the bot is invited and schedules a join 1 minute before the start.
- **Ad-hoc:** paste a meeting URL into the dashboard, or use a CLI command (`meetings join <url>`).
- **Auto-join policy** (`policy.yml`): `invited_only` (default) | `all_internal_meetings` | `manual`.

### 3.4 Bot lifecycle
`scheduled → joining → waiting_in_lobby → awaiting_consent → recording → leaving → captured → processing → ready → delivered`
(also possible end states: `not_admitted`, `consent_declined`, `stopped_by_attendee`)

#### 3.4.1 Consent model: the attendees decide (decided 2026-11-19)

**The bot records only when the attendees let it.** If they don't admit it or don't allow it, nothing is recorded. There is no workaround and no "record anyway" setting.

**Gate 1: admission.** The bot always asks to join under the visible name `Lab Notetaker (recording)`. The host sees this request in the lobby or "Ask to join" prompt and decides.
- Not admitted within `lobby_timeout_minutes` (10), or **denied** → state `not_admitted`. Nothing was captured. The organiser gets a short note ("the notetaker was not admitted"). **The bot does not retry.**

> **Decision 2026-11-21 (owner):** being in the meeting is enough. When the bot is let in automatically it records at once (`consent_method` "joined") and posts the "this meeting is being recorded" notice; "stop recording" or removing the bot still stops and discards. The allow step below is kept as an option: `consent.require_chat_allow_if_auto_admitted: true`.

**Gate 2: explicit allow, needed only when admission was automatic.** *(optional since 2026-11-21)* Meet and Teams may let an invited or same-organisation account in without asking, depending on tenant and meeting settings. Being let in automatically is not consent, so in that case:
1. The bot joins with its **microphone and camera off and captures nothing**.
2. It posts the consent message in chat (EN/FA/AR) asking someone to reply **`allow`** (also accepted: `اجازه`, `موافقم`, `موافق`, `سماح`, `yes record`).
3. When an `allow` reply from a non-bot participant is seen, recording starts. Who allowed it, and when, is logged in `meetings.consent_*`.
4. No allow within `consent_wait_minutes` (default 5), or a `no` / `stop recording` reply → state `consent_declined`. The bot leaves, and nothing is kept.

**During the meeting:** anyone can type `stop recording` (or `توقف` / `ضبط نکن` / `أوقف`), or the host can remove the bot.
- The bot stops and leaves straight away.
- What was already captured is **discarded by default** (`on_stop: discard`). The alternative is `keep_until_stop`, which keeps the audio up to the stop point and is chosen per lab policy, not per meeting.
- Late joiners see the bot in the participant list and the pinned or reposted notice. The bot reposts the notice whenever new participants join (`renotice_on_join: true`).

**Practical setup that keeps Gate 1 meaningful:** if IT configures the bot accounts so they **do not bypass the lobby** (Teams: "Who can bypass the lobby" excludes the bot; Meet: the bot is not on the invite, or the host-management setting is on), the host's click on "Admit" *is* the consent, and Gate 2 rarely fires. The bot works correctly either way.

- **Leave conditions:** the bot is the only participant for more than 2 minutes, the meeting ends, a hard cap of 4 hours is reached, the host removes the bot, or a stop command is given.
- During the call the bot also captures a **metadata stream**: participant list with join/leave times, and the **active-speaker indicator** sampled every 250 ms. §5 depends on this.

### 3.5 Capture format
- Audio: 48 kHz stereo while capturing, then normalised to 16 kHz mono FLAC (for ASR) plus a 64 kbps Opus/M4A file (for attendees).
- Video, optional per policy: 720p H.264 MP4.
- Every capture writes a `capture.json` sidecar containing meeting URL, platform, start/end times in UTC, participant roster, the active-speaker timeline and the bot version.

---

## 4. Transcription (passive / batch)

The pipeline starts when the bot leaves. Each stage is **idempotent, keyed on `meeting_id` + stage**, and a failure costs only that stage, the same way `pipeline.py` already works.

```
capture → preprocess → language ID → ASR → diarization → speaker attribution
       → post-process → summarise/extract → render exports → (review) → deliver
```

### 4.1 Record, cut into chunks, send to the AI (decided 2026-11-19)
**No transcription runs on our server.** The server only records the meeting, cuts the audio into chunks and sends them to a cloud AI, which does the transcription. That is why the server can be small (§11).

1. **Record:** the bot records the whole meeting as one continuous audio file: 16 kHz mono FLAC to send to the AI, plus a 64 kbps Opus file for attendees.
2. **Cut into chunks:**
   - The target chunk length is **5 minutes** (`chunking.target_seconds`, allowed range 2–10 minutes).
   - Each cut is made at the nearest **silence** to the target, found with ffmpeg `silencedetect`. No AI model is needed for this, and it means words are not cut in half.
   - Each chunk overlaps the previous one by **10 seconds**. This overlap is how the chunks are joined back together and how speakers are linked across chunks (§5.3).
   - Each chunk records `meeting_id, seq, start_ms, end_ms, sha256`.
3. **When chunks are sent** (`chunking.send_mode`):
   - `after_meeting` (default): all chunks go when the meeting ends.
   - `rolling`: each chunk goes as soon as it is complete, so notes are ready a few minutes after the meeting. This is still not live transcription: nobody sees text during the call.
4. **Upload:** up to 4 chunks in parallel, retried with backoff. Each send is idempotent on `(meeting, seq, provider)`, so a retry never creates duplicate text. If a chunk fails for good, the transcript shows a **visible gap**, e.g. `[00:35:00–00:40:00 — not transcribed]`. Gaps are never hidden.
5. **Join the chunks back together:**
   - The AI's timestamps start from zero in each chunk, so `start_ms` is added to put them back on the meeting clock.
   - Inside each 10-second overlap the same words come back twice. We keep the copy from the chunk where those words sit farther from the chunk's edge, because models are least accurate at the edges.
6. **Clean up:** the provider is used with no-retention / no-training settings, and deletion is requested where the API supports it. Local chunk files are deleted once the transcript is final. The full recording is kept only as long as the retention policy allows (§8).

### 4.2 Which AI does which job
There are two different jobs:

| Job | What can do it |
|---|---|
| **Speech → text, with voices split apart** | A speech-capable AI: Azure AI Speech, OpenAI transcription models, Gemini, ElevenLabs Scribe |
| **Summary, action items, translation, cleanup** | Claude, GPT or Gemini (`llm.provider`) |

**Claude cannot take audio input, so it cannot transcribe.** Claude is used for the second job only. Typical combinations:
- **ElevenLabs Scribe → Claude** (**chosen 2026-11-19**)
- Azure Speech → Claude (fallback for sensitive meetings, §8)
- **OpenAI transcription → GPT or Claude**
- **Gemini for both jobs**

The bake-off (§9) decides which one is used.

**Published evidence (checked 2026-11-19), which sets the bake-off order:**
1. **ElevenLabs Scribe (v2/v3).** It was best in an independent May 2026 academic benchmark on **Saudi Arabic–English and Persian–English code-switching**: 13.2% WER versus 38.6% for gpt-4o-transcribe, with Azure, Google Chirp 3 and Deepgram also tested. An independent multilingual-conversation benchmark also ranks it first on code-switching. It is cheap (~$0.20/h). **Open issue:** where it processes and stores data, so check for a DPA and a zero-retention option.
2. **Gemini (Flash).** It led one small, vendor-run test on UAE Gulf Arabic voice messages (84%). Worth testing, especially for Gulf dialects.
3. **Azure AI Speech.** Behind in the code-switching study, but it is the only candidate with a **UAE data region**. This makes it the fallback for meetings flagged `sensitive` if Scribe's data terms don't pass §8.
4. **OpenAI gpt-4o-transcribe.** Best overall on one multi-dialect Arabic benchmark (35% WER), but weak on code-switching. Tested last.

No published benchmark covers Omani or Qatari speech specifically, so the §9 evaluation set is the deciding evidence.

| Transcription candidate | fa | Gulf ar | en | Splits voices | Data region | Notes |
|---|---|---|---|---|---|---|
| **Azure AI Speech** | ✓ | ✓ locales ar-OM/AE/SA/QA | ✓ | ✓ | **UAE North** | You already use Microsoft. Best fit for data residency. |
| **OpenAI** transcription (incl. the diarizing variant) | ✓ | ✓ | ✓ | ✓ | US/EU | The diarizing variant can accept **short reference clips of known speakers**, which is useful for §5.4. Check the current API before relying on it. |
| **Gemini** (audio input) | ✓ | ✓ | ✓ | through the prompt | depends on Google Cloud region | Can be told the participant list. Timestamps and speaker labels are less reliable, so validate them. |
| **ElevenLabs Scribe** | verify | ✓ | ✓ | ✓ | US/EU | Persian quality needs to be checked |

**Data note:** every meeting's audio now leaves the server, clinical meetings included. The chosen provider therefore **must** pass §8 (DPA, region, no retention). Meetings flagged `sensitive` (calendar keywords, or an organiser tick) go only to `asr.sensitive_provider`. That is Scribe once its DPA and zero-retention terms are approved for clinical audio; until then it is Azure in UAE North. If no provider is approved for sensitive meetings, the bot does **not** record them.

### 4.3 Transcriber interface
```python
class Transcriber(Protocol):
    def transcribe(self, chunk: Chunk, hints: TranscribeHints) -> list[AsrSegment]: ...
# TranscribeHints: languages, locale, glossary, participant names, reference clips (§5.4)
# AsrSegment: start, end, text, words[(w, start, end, conf)], language, confidence,
#             chunk_speaker ("A", "B", … — only meaningful inside this one chunk)
```

### 4.4 Multilingual and code-switching (Persian / English / Arabic)
This is the hardest requirement. The design handles it in layers:

1. **Per-segment language ID.** Ask the provider for language ID on each segment, not once per chunk. Store `language` per segment.
2. **Constrained decoding.** `policy.meetings.languages: [fa, en, ar]` limits detection to these three, which avoids Persian being misdetected as Urdu/Arabic or vice versa. A meeting can carry a hint like `primary_language: fa`.
3. **Code-switch handling.** When a segment has low language-ID confidence, or the top two languages are close, transcribe it with both candidates and keep the higher-likelihood result. Alternatively, use a provider that handles mixed speech natively, if the bake-off shows one does.
4. **Vocabulary hints.** A per-lab glossary (test names, referrer/clinic names, staff names, drug and analyte names in all three scripts) is passed as an ASR prompt/hint and used again in LLM cleanup.
5. **Script normalisation.** Persian text is normalised with Persian ی/ک instead of Arabic ي/ك, ZWNJ (نیم‌فاصله) handling and digit policy. Arabic text keeps Arabic forms. Do not "fix" one language into the other.
6. **Arabic: all Khaliji (Gulf) dialects (decided 2026-11-19).** Spoken Arabic in meetings is expected to be Gulf dialect, not MSA. Dialect speech is the weakest area for most ASR, so it gets its own handling. See §4.4.1.

#### 4.4.1 Khaliji Arabic coverage

**Primary dialects (decided 2026-11-19): Omani, Emirati, Saudi, Qatari.** These four drive provider choice, locale routing, the glossary and the acceptance targets. Kuwaiti and Bahraini are still transcribed (§9 includes a smaller sample) but they don't block the pilot.

**Dialects in scope:**

| Dialect group | Varieties | Notes for ASR |
|---|---|---|
| **Omani** | Muscat/coastal, interior, **Dhofari** (Salalah) | Dhofari differs noticeably. **Shehhi/Kumzari** (Musandam) and the Modern South Arabian languages (Jibbali/Shehri, Mehri) are **not Arabic dialects**, are not supported by any mainstream ASR, and are out of scope (they are flagged, not transcribed). |
| **Emirati** | Abu Dhabi, Dubai, northern emirates, Bedouin varieties | ك→چ (ch) and ق→g/j shifts |
| **Saudi (Gulf side)** | Eastern Province (Hasawi/Qatifi), **Najdi** | Najdi is included because it is common in Gulf business settings. **Hijazi** is also included, as "Saudi Arabic" is often Hijazi in practice. |
| **Kuwaiti** | Kuwaiti | Many Persian, Hindi and English loanwords |
| **Bahraini** | Arab (Sunni) and **Baharna** (Shia) varieties | Two distinct sound systems on the same island |
| **Qatari** | Qatari | Close to Najdi/Emirati |
| **Gulf contact varieties** | Gulf Pidgin Arabic (used with South Asian staff), Gulf Arabic mixed with English or Persian | Common in a lab with expatriate staff. Expect poor accuracy and flag it for review. |

**Design rules**
- **Language ID gives `ar` only.** Whisper-style models and most cloud models cannot reliably tell dialects apart. A *dialect tag* (`ar-OM`, `ar-AE`, `ar-SA`, `ar-KW`, `ar-BH`, `ar-QA`, `ar-gulf-unknown`) is stored per **speaker** as a hint. It comes from the participant profile, the meeting hint, or after-the-fact LLM classification of the transcript, and it is never guessed from a name.
- **Locale routing on the cloud route.** Providers with Gulf locales, e.g. Azure `ar-OM`, `ar-AE`, `ar-SA`, `ar-KW`, `ar-BH`, `ar-QA`, receive the speaker's or meeting's locale when it is known. Otherwise they get the policy default (`ar-OM`) together with multi-language ID. The bake-off measures whether a locale-specific model actually beats a generic one per dialect. If it doesn't, routing turns off.
- **Spelling policy: transcribe what was said, in standard Arabic letters.** Dialect words stay dialect (e.g. شلونك، وايد، ابغى، زين، يالله). They are **not** converted to MSA in the verbatim transcript. Sound shifts are written with the standard letter (كيف not چيف, قال not ﮔال), so search and the glossary keep working. The reading is preserved in the audio.
- **MSA or English only in derived outputs.** Summaries and action items are written in MSA or English (per `summary_language`). The optional `text_msa` translation track sits next to the dialect original, the same way the other translations do.
- **Gulf glossary.** The §4.4 glossary gets dialect forms of lab vocabulary (e.g. common Gulf names for tests, fasting, sample collection, results, payment). This is built with staff from real calls, not invented.
- **Low-confidence handling.** Arabic segments below `asr.arabic.review_threshold` are highlighted in the transcript view and excluded as sources for action items unless a human confirms them. This is the "silence is never evidence" rule applied to bad audio.
- **Arabizi.** Chat messages captured from the meeting chat (§3.4) may be written in Latin-script Arabic ("shlonak", "inshallah"). They are stored as written and not transliterated in Stage 1.
7. **Translation is a parallel track and never replaces the original.** Each segment keeps `text_original`. Optional `text_en` / `text_fa` / `text_ar` are produced by the LLM. Exports show the original by default, with a translation column or a separate file per policy.

### 4.5 Post-processing (LLM, optional)
A light cleanup pass covers punctuation, glossary term fixes and removal of disfluencies only in the "clean" variant. **The verbatim transcript is always kept.** The LLM is told to never add content. A diff check rejects any cleanup whose word count differs from the verbatim by more than 15%.

---

## 5. Speaker recognition: who said what

### 5.1 The problem
Sending audio to an AI in chunks creates two separate problems:

1. **The AI hears voices, not names.** It can tell that two different people are speaking and label them `Speaker A` and `Speaker B`, but it has no way of knowing that A is Ahmed.
2. **Labels reset in every chunk.** Each chunk is processed on its own, so `Speaker A` in chunk 3 and `Speaker A` in chunk 4 may be **different people**.

**The answer is that names come from the meeting platform, not from the AI.**

### 5.2 Layer 1: the bot records who is talking (main source)
Google Meet and Teams both highlight the person who is currently speaking (the ring or outline around their tile). While recording, the bot reads that highlight every 250 ms and saves a **speaker timeline** on the meeting clock:

```
meeting time   00:01:02 ─ 00:01:09   Ahmed Al-Balushi
               00:01:09 ─ 00:01:31   Dr. Sara
               00:01:31 ─ 00:01:33   Ahmed Al-Balushi
               …
```

This timeline is independent of how the audio is chunked, because it is measured in meeting time.

### 5.3 Layer 2: match the AI's voice labels to names, chunk by chunk
For each chunk:
1. The AI returns segments labelled `A`, `B`, `C` with timestamps. They are shifted to meeting time (§4.1 step 5).
2. For each label, the code checks **who the platform highlighted** during that label's segments, allowing for the UI's ~0.6 s lag.
3. If **at least 60%** of a label's speaking time matches one participant, and the next-best participant is at least 20 points behind, the label gets that name. Otherwise it is `Unknown speaker`.

```
chunk 4:  AI "A" spoke 00:20:03–00:20:40  → platform showed Dr. Sara 92% of that time → "Dr. Sara"
          AI "B" spoke 00:20:41–00:21:10  → platform showed Ahmed 88%               → "Ahmed"
chunk 5:  AI "A" spoke 00:25:02–00:25:30  → platform showed Ahmed 90%               → "Ahmed"
```

This removes the reset problem. It doesn't matter that "A" means a different person in chunk 5, because every label is turned into a **name** using the platform timeline before chunks are joined.

**Unnamed voices across chunks:** when a voice can't be named (see §5.5), the 10-second overlap links it. The same words appear at the end of chunk *n* and the start of chunk *n+1*, so the label they have in each chunk is the same person. This gives `Unknown speaker 1` a consistent identity through the whole meeting.

### 5.4 Layer 3: give the AI reference clips (if the provider supports it)
Some transcription models (e.g. OpenAI's diarizing model) accept **short audio clips of known speakers** along with the audio.
- After chunk 1, the code cuts a clean 5–10 second clip of each named person, taken from a moment when **only** they were highlighted.
- It sends those clips with every later chunk, so the AI labels those voices **by name directly**.
- Layer 2 still runs as a cross-check. If the two layers disagree, the platform timeline wins and the disagreement is logged.
- The clips are used **only within that meeting** and deleted when it is processed. Nothing is kept as a voiceprint.

### 5.5 Layer 4: hints from the conversation (weak, suggestions only)
- The LLM gets the participant list and can **suggest** a name for an unknown voice from context, e.g. someone says "thank you, Fatma" and then a new voice answers.
- These are shown in the transcript as *suggested*. They are never applied automatically and never used to assign action items.

### 5.6 Hard cases
| Case | What happens |
|---|---|
| **Several people on one laptop** (meeting room) | The platform shows one tile, e.g. "Room 3". The AI splits the voices, which are shown as `Room 3 · Speaker 1/2`. Overlap linking (§5.3) and reference clips (§5.4) keep them consistent. The organiser renames them once. |
| **Two people talking at once** | The platform may highlight both. Segments are marked `overlap` and attributed using the AI's voice split. |
| **Phone dial-in** | Named by phone number, or `Caller 1` |
| **Uploaded file** (no platform timeline) | The AI's voice split only. If the file fits within the provider's limit, it is sent **as one piece** so labels stay consistent. All names come from the organiser renaming speakers. |
| **Can't decide** | `Unknown speaker N`. **Never guessed.** A wrong name is worse than no name. |

### 5.7 Human correction
In the transcript view, the organiser can rename `Unknown speaker 2 → Dr. X` once, and it applies to the whole meeting. Every label keeps a record of how it was decided (`platform | reference_clip | overlap_link | manual | none`) and its confidence.

### 5.8 Metrics
Speaker-attribution accuracy is the share of words attributed to the correct **named** person. It is measured per platform (Meet and Teams) on the evaluation set (§9).

---

## 6. Outputs: parity with Fathom / Fireflies

### 6.1 AI notes (LLM layer: Claude / GPT / Gemini via `LlmProvider`)
Generated from the transcript with speaker names and timestamps. Every item links back to the transcript timestamp it came from.

- **Overview:** 3–5 sentences.
- **Key points / topics**, split into chapters with timestamps.
- **Decisions made.**
- **Action items:** task, owner (a resolved speaker, or "unassigned"), due date only if one was said, and a source timestamp.
- **Open questions / follow-ups.**
- **Attendees and talk-time %** for each speaker.

Long meetings are summarised map-reduce style: per chapter first, then combined. The output language follows `policy.meetings.summary_language`: `meeting_primary` | `en` | `fa` | `ar` | `per_recipient`.

**Grounding rule:** the prompt requires every decision and action item to cite a segment ID. Items whose cited segment does not support them, checked by a second cheap LLM pass, are dropped and logged.

### 6.2 Export files

| File | Format | Contents |
|---|---|---|
| `summary.pdf` / `summary.docx` | PDF, DOCX | AI notes (§6.1) |
| `transcript.docx` / `transcript.pdf` | DOCX, PDF | `[00:12:31] Dr. X: …` with speaker colours. Optional translation column. |
| `transcript.txt` / `.md` | text | Plain transcript |
| `transcript.srt` / `.vtt` | subtitles | Subtitles for the recording, with speaker prefix |
| `transcript.json` | JSON | Full structure: segments, words, speaker, language, confidence, attribution method |
| `recording.m4a` / `recording.mp4` | media | Audio, and video if enabled |
| `action_items.csv` | CSV | Import into a task tool |
| Share page | HTML (dashboard) | Player synced to transcript, search, speaker filter, notes |

**RTL requirements:** PDF and DOCX output must render Persian and Arabic correctly. That means right-to-left paragraphs, proper glyph shaping, and bidi handling for mixed-direction lines (e.g. an English test name inside a Persian sentence). Embed fonts (Vazirmatn for Persian, Noto Naskh Arabic, Noto Sans for Latin). Render PDFs with WeasyPrint from HTML, which does shaping via HarfBuzz, and DOCX with python-docx with the `w:bidi`/`w:rtl` properties set. Golden-file tests cover a mixed fa/en/ar sample.

### 6.3 Delivery
- **Default: review before send.** The organiser gets "Notes ready, review" with a dashboard link. They can rename speakers, edit the summary and tick recipients, then press Send. `policy.meetings.delivery: review_first | auto_internal_only | auto_all`.
- The email contains the summary inline (in the summary language), the action items, the share link and attachments (summary PDF + transcript DOCX by default; set the list in policy).
- **Recipients:** the calendar invitees. External (non-lab-domain) attendees get the email **only** when the policy allows it **and** the organiser approves.
- Sent through the dedicated `notetaker@` mailbox (SMTP / Graph `sendMail`). Each send is logged in the `deliveries` table, and the send is idempotent per (meeting, recipient, version).
- Share links are signed, expire (default 30 days), and are limited to invitees when the dashboard is behind auth.

---

## 7. Data model (own schema, `meetings_*`)

```
meetings        id, platform, url, title, organiser, scheduled_start, actual_start/end,
                status, primary_language, consent_notice_sent_at,
                consent_method (admitted|chat_allow), consent_by, consent_at, stopped_by?, stopped_at?
participants    id, meeting_id, display_name, email?, join/leave times, is_bot, is_external
captures        id, meeting_id, audio_path, video_path?, sidecar_json, sha256
speaker_tracks  id, meeting_id, cluster_label, participant_id?, method (sdk|ui|voice|manual|none),
                confidence
segments        id, meeting_id, start_ms, end_ms, speaker_track_id, language, lang_conf,
                text_verbatim, text_clean?, translations(json), asr_conf, overlap
notes           id, meeting_id, version, language, overview, chapters, decisions,
                action_items(json), model, prompt_version
artifacts       id, meeting_id, kind, format, path, sha256, version
deliveries      id, meeting_id, artifact_version, recipient, status, sent_at, error
chunks          id, meeting_id, seq, start_ms, end_ms, sha256, provider, status, attempts
speaker_timeline id, meeting_id, participant_id, start_ms, end_ms   -- from the platform highlight
```

Media is stored on a volume/object store with encryption at rest. Retention is configurable per artifact kind (§8).

---

## 8. Privacy, consent and compliance

- **Consent:** the attendees decide (§3.4.1). Recording happens only after the host admits the bot, or, when the bot was let in automatically, after a participant types `allow`. Anyone can stop it at any time, and by default what was captured is then discarded. Every consent event (admitted by / allowed by / stopped by, with timestamps) is stored with the meeting and shown in the export footer. **OPEN QUESTION 3:** confirm with legal that host admission plus the chat notice is enough under local law (e.g. Oman's PDPL), especially when external attendees are present.
- **Clinical data:** meetings may include patient-identifiable information. All transcription is done by a cloud AI (§4.1), so **every meeting's audio leaves the server**. Meetings flagged `sensitive` go only to `asr.sensitive_provider` (Scribe once approved for clinical audio, otherwise Azure UAE North); if none is approved, they are not recorded. Providers must have a DPA, an in-region endpoint where available, and no retention or training on our audio, and redaction (reusing comms-monitor's redactor) runs **before** any LLM call when the provider is external, with the same caveat that free text can survive redaction.
- **Voiceprints are biometric data:** opt-in per person, revocable (revoking deletes the embedding), never inferred for external attendees.
- **Retention:** e.g. raw audio/video 90 days, transcripts and notes 1 year, deliveries log 2 years. **OPEN QUESTION 4.**
- **Access:** only invitees and admins can see a meeting. No cross-meeting search for non-admins in Stage 1.

---

## 9. Evaluation and acceptance criteria (Stage 1)

**Evaluation set:** 15–25 real internal meetings (with consent), or scripted ones. Each needs hand-corrected reference transcripts and speaker labels. Coverage:
- English only, Persian only, and mixed fa/en and ar/en.
- **Khaliji Arabic, primary dialects, at least 45 minutes of speech each, from at least 3 different speakers:**
  - **Omani**, including at least 15 minutes of Dhofari
  - **Emirati**
  - **Saudi**: Najdi + Hijazi + Eastern, at least 15 minutes each
  - **Qatari**
- **Secondary dialects, at least 15 minutes each:** Kuwaiti and Bahraini. Plus a Gulf Pidgin sample and an MSA control.
- Reference transcripts follow the §4.4.1 spelling policy, written by native speakers of each dialect.
- Arabic WER/CER is computed after standard normalisation: alef/hamza forms → ا, ة→ه, ى→ي, diacritics removed. Without it, spelling variation counts as errors.

| Metric | Target (pilot) |
|---|---|
| WER, English | ≤ 12% |
| CER/WER, Persian | ≤ 18% WER (also report CER) |
| WER, Arabic MSA (control) | ≤ 20% |
| WER/CER, **primary** Khaliji dialects (Omani, Emirati, Saudi, Qatari), each separately | ≤ 30% WER on **each one**. A pilot-blocking failure if any of the four is above this. |
| WER/CER, secondary dialects (Kuwaiti, Bahraini) | Report only. Above 40% shows as "low-confidence dialect" in the UI. |
| Language-ID accuracy per segment (mixed meetings) | ≥ 90% |
| Speaker-attribution accuracy (named, online meetings) | ≥ 90% of words |
| Action items: precision / recall vs human list | ≥ 0.8 / ≥ 0.7 |
| Hallucinated summary items (unsupported by transcript) | 0 in eval set |
| Turnaround, 60-min meeting → notes ready | ≤ 15 min (`after_meeting`), ≤ 5 min (`rolling`) |
| Bot join success (invited, admitted) | ≥ 95% |

The bake-off runs every candidate ASR provider in §4.3 against this set. **The provider decision is recorded in this spec with the numbers behind it.**

---

## 10. Configuration (`config/policy.yml` → `meetings:`)

```yaml
meetings:
  platforms: [google_meet, teams]    # add zoom in Stage 2 if needed
  accounts:                          # signed-in bot identities (credentials in .env)
    google_meet: notetaker@example-lab.com
    teams: notetaker@example-lab.com
  calendars: [google, microsoft]     # read-only pollers
  auto_join: invited_only            # invited_only | all_internal_meetings | manual
  bot_display_name: "Lab Notetaker (recording)"
  consent:
    require_admission: true          # always ask to join; never bypass
    require_chat_allow_if_auto_admitted: true
    consent_wait_minutes: 5
    allow_words: [allow, yes record, اجازه, موافقم, موافق, سماح]
    stop_words: [stop recording, no, توقف, ضبط نکن, أوقف]
    on_stop: discard                 # discard | keep_until_stop
    renotice_on_join: true
  consent_message:
    en: "Lab Notetaker would like to record and transcribe this meeting. Reply 'allow' to start. Type 'stop recording' or remove me at any time to stop."
    fa: "دستیار یادداشت آزمایشگاه می‌خواهد این جلسه را ضبط و پیاده‌سازی کند. برای شروع «اجازه» بنویسید. هر زمان با نوشتن «توقف» یا حذف من، ضبط متوقف می‌شود."
    ar: "يرغب مساعد الملاحظات في تسجيل هذا الاجتماع وتفريغه نصيًا. اكتب «موافق» للبدء. اكتب «أوقف» أو أزلني في أي وقت للإيقاف."
  record_video: false
  languages: [fa, en, ar]
  arabic:
    expected: khaliji                # khaliji | msa | mixed
    default_locale: ar-OM            # used when a speaker/meeting dialect is unknown
    primary_dialects: [ar-OM, ar-AE, ar-SA, ar-QA]   # drive provider choice and acceptance
    secondary_dialects: [ar-KW, ar-BH]               # supported, report-only
    locale_routing: true             # turned off per dialect if the bake-off shows no gain
    review_threshold: 0.55           # segment confidence below this is highlighted and not used for action items
    msa_track: false                 # produce text_msa next to the dialect original
  summary_language: meeting_primary  # meeting_primary | en | fa | ar | per_recipient
  translations: [en]                 # extra transcript translations to produce
  chunking:
    target_seconds: 300              # 5-minute chunks, cut at the nearest silence
    overlap_seconds: 10
    send_mode: after_meeting         # after_meeting | rolling
    parallel_uploads: 4
  asr:                               # all transcription is done by a cloud AI; nothing runs locally
    provider: elevenlabs_scribe      # chosen 2026-11-19 (alternatives: azure_speech | gemini | openai)
    model: scribe_v3
    diarize: true                    # Scribe's voice split → matched to names via the platform timeline (§5)
    keyterms: glossary               # lab glossary sent as keyterm prompts (+~$0.05/h)
    language: auto                   # fa / ar / en per segment; Scribe handles code-switching
    sensitive_provider: azure_speech # until Scribe's DPA/zero-retention is approved for clinical audio; null = do not record
    sensitive_region: uaenorth
    sensitive_keywords: [patient, clinical, "case review", بیمار, مریض, مريض]
    no_retention: true
  speakers:
    source: platform_timeline        # names come from Meet/Teams active-speaker highlight
    ui_speaker_lag_ms: 600
    min_overlap_share: 0.6
    min_margin: 0.2
    reference_clips: auto            # send per-meeting clips of named speakers if the provider supports it
    llm_suggestions: true            # shown as "suggested", never applied automatically
  llm:
    provider: anthropic              # anthropic | openai | gemini | openai_compatible
    model: claude-sonnet-5-5
    redact_pii: true
  delivery:
    mode: review_first               # review_first | auto_internal_only | auto_all
    allow_external_recipients: false
    attachments: [summary.pdf, transcript.docx]
    share_link_ttl_days: 30
  retention_days: { media: 90, transcript: 365, deliveries: 730 }
  limits: { max_meeting_minutes: 240, lobby_timeout_minutes: 10, alone_timeout_minutes: 2 }
```

Credentials go in `.env`: calendar read-only, bot meeting account(s), the notetaker mailbox send credential, and ASR/LLM API keys. The send credential is the **only** write-capable secret in the repo, and it is scoped to the notetaker mailbox.

---

## 11. Components and deployment

| Component | Container | Notes |
|---|---|---|
| `meetings-scheduler` | 1 | Calendar poller and join scheduler |
| `meetings-bot` | fixed pool of 3 (usually 1 busy) | Playwright + Chromium + Xvfb + PulseAudio + ffmpeg. Chromium starts only per meeting. Incoming video off. Records audio and the speaker timeline. |
| `meetings-worker` | 1 | Chunking, upload to the AI, stitching, speaker matching, summary, exports. Mostly waiting on network, so it uses very little CPU. DB-backed queue. |
| `meetings-web` | shared with or next to `web` | Transcript/share pages, review and send, speaker rename |

CLI: `meetings join <url>`, `meetings upload <file>`, `meetings process <id> [--from-stage X]`, `meetings export <id> --format …`, `meetings send <id>`.

**Hardware (no GPU, no local transcription, decided):** the server records and uploads; it does not transcribe. Suggested size is **4 vCPU / 8 GB RAM / 100 GB disk**.
- **Load profile (decided 2026-11-19):** usually 1 meeting at a time, with a peak of **3 at once**. The server is sized for the peak, because a bot that runs short of CPU drops audio, and that audio can't be recovered.
- Each live bot (Chromium + Xvfb + ffmpeg, **incoming video turned off**) needs about 1 vCPU and 1.5 GB RAM, so 3 bots fit at the same time.
- **Idle bots cost almost nothing.** The 3 bot containers stay running, but Chromium is started only when a bot picks up a meeting and is closed when it leaves. With 1 meeting running, the server uses about 1.5 vCPU / 3 GB in total.
- **A 4th meeting at the same time** is not recorded. The organiser gets a note ("notetaker busy"), and the dashboard counts how often this happens, so the pool can be raised (`bot.pool_size`) if it occurs regularly.
- The worker only runs ffmpeg and network calls.
- Media at 64 kbps Opus is about 30 MB per hour, plus video if enabled.

These figures are checked on the real VM before the pilot.

---

### 11.1 Server requirements: checklist for IT

#### A. Virtual machine (CPU-only)
| Item | Minimum | Recommended | Why |
|---|---|---|---|
| CPU | 4 vCPU, x86_64 | 6 vCPU | Each live bot uses about 1 vCPU. Transcription is done by the cloud AI, not here. |
| RAM | 8 GB | 12 GB | 3 bots × 1.5 GB + Postgres + web + worker |
| Disk | 100 GB SSD | 250 GB SSD | Images about 5 GB, audio about 30 MB/h (video about 300 MB/h if enabled), chunk files |
| Encryption | Disk encrypted at rest | same | Recordings contain clinical speech |
| OS | Ubuntu 24.04 LTS | same | |
| Software | Docker Engine 27+ with Compose plugin, NTP time sync on | same | Transcript timestamps and consent logs depend on an accurate clock |

If comms-monitor runs on the same VM, add 1 vCPU and 2 GB RAM.

#### B. Containers (docker compose)
| Service | Count | Settings |
|---|---|---|
| `meetings-web` | 1 | Port 8001, published only to localhost / the reverse proxy |
| `meetings-scheduler` | 1 | Calendar polling, join scheduling |
| `meetings-bot` | **fixed pool of 3** (`bot.pool_size`) | `shm_size: 2gb`, Chromium sandbox through a seccomp profile (not `--no-sandbox`), non-root user. Each bot takes jobs from the queue, so **no Docker socket is mounted**. |
| `meetings-worker` | 1 | Chunk, upload, stitch, name speakers, LLM summary, exports. CPU limit 1 core. |
| `db` (Postgres 16) | 1 | Needed here instead of SQLite because bots, worker and web all write at the same time |

Volumes: `meetings-media` (recordings + exports, encrypted disk), `meetings-db`, and `bot-profiles` (signed-in browser sessions; keep these as private as the credentials).

#### C. Network
**Outbound (firewall allow-list):**
| Purpose | Destination | Ports |
|---|---|---|
| Google Meet web + media | `meet.google.com`, `*.google.com`, `*.googleapis.com`, `*.gstatic.com` | TCP 443, **UDP 19302–19309** |
| Teams web + media | `teams.microsoft.com`, `*.teams.microsoft.com`, `teams.live.com`, `login.microsoftonline.com`, `*.skype.com`; Microsoft media ranges 13.107.64.0/18, 52.112.0.0/14, 52.122.0.0/15 | TCP 443, **UDP 3478–3481** |
| Calendar + mail (Graph / Google APIs) | `graph.microsoft.com`, `www.googleapis.com` | TCP 443 |
| Transcription (ElevenLabs Scribe) | `api.elevenlabs.io` | TCP 443 |
| Transcription for sensitive meetings (Azure, if used) | `uaenorth.stt.speech.microsoft.com` | TCP 443 |
| LLM | e.g. `api.anthropic.com` (or the chosen provider) | TCP 443 |
| Sending mail (if SMTP instead of Graph) | the lab's mail server | TCP 587 |

If the UDP ports are blocked, the meeting still works over TCP 443, but audio quality drops and gaps are more likely. **Open the UDP ports.**

**Inbound:** only HTTPS to the dashboard, through the existing reverse proxy and internal authentication. The bots need **no** inbound ports.

#### D. Accounts and permissions IT must create
**Google Workspace**
1. User account `notetaker@<lab-domain>`, licensed for Meet.
   - The bot signs in once by hand, and the session is saved in `bot-profiles`.
   - Ask IT for one of the following: exclude this account from 2-step verification challenges when signing in from the server's IP, **or** let us use a security key / backup codes for re-login.
2. Calendar read access, through either:
   - a service account with domain-wide delegation limited to `calendar.readonly`, or
   - OAuth consent from each organiser who opts in.
3. (Stage 2) Meet REST API read scopes for fetching recordings after the meeting.

**Microsoft 365 / Entra ID**
1. Licensed user `notetaker@<lab-domain>` with Teams.
   - **Excluded from "who can bypass the lobby"**, so the host's "Admit" click is the consent (§3.4.1).
   - Conditional Access: allow sign-in from the server's IP without an interactive MFA prompt each time (a trusted-location rule), or IT agrees to a re-login process.
2. Entra **app registration**, with:
   - `Calendars.Read` (application permission), **limited to opted-in mailboxes** by an application access policy / RBAC for Applications
   - `Mail.Send`, **limited to the `notetaker@` mailbox only**. This is the only send right in the system.
   - (Stage 2) `OnlineMeetingRecording.Read.All` and `OnlineMeetingTranscript.Read.All`, plus a Teams application access policy
3. **ElevenLabs API key** (business plan with a DPA). Ask for **zero-retention mode** and confirm the data-processing region.
4. Only if Scribe isn't approved for clinical audio: an **Azure AI Speech resource in UAE North** for meetings flagged `sensitive`.

**Other**
- An LLM API key (Anthropic, OpenAI or Google: whichever is approved).

#### E. Operations
- Daily Postgres backup. A media retention job runs nightly (§8 retention).
- Alerts for: disk above 80%, chunk uploads failing repeatedly, a bot sign-in that has expired (the bot cannot join), and failed deliveries.
- Logs go to the existing log stack. The logs must **never** contain transcript text or audio paths with participant names.

### 11.2 AI cost estimate (list prices checked 2026-11-19; confirm before signing up)

**Transcription** (billed by audio length; the 10-second chunk overlap adds about 3%):

| Provider | Per hour of audio | Per minute | Notes |
|---|---|---|---|
| Azure AI Speech, batch | ~$0.18 | ~$0.003 | Voice splitting included. Regional price may differ. MAI-Transcribe-2 has a promotional $0.10/h through 2026, but its Persian/Gulf Arabic quality has not been checked. |
| ElevenLabs Scribe v3 | $0.20 (+$0.05 with keyterm hints) | ~$0.0035–0.004 | |
| OpenAI gpt-4o-transcribe(-diarize) | ~$0.36 | ~$0.006 | The diarize variant's listing is unclear, so verify it. |
| Gemini (audio input) | ~$0.10–0.30 | ~$0.002–0.005 | Token-based (about 25 audio tokens/s), plus output tokens. Rough figure. |

**Summary / action items with Claude.** A 1-hour meeting is roughly 9,000 words. Persian and Arabic use more tokens per word, so the estimate assumes about 30k tokens of transcript. Summary, action items and the grounding check together come to about 70k input and 10k output tokens per meeting hour.

| Model | $/1M input / output | Summary per meeting hour |
|---|---|---|
| Claude Haiku 5.5 | $0.10 / $0.50 | ~$0.01 |
| **Claude Sonnet 5.5** (spec default) | $2 / $10 | **~$0.25** |
| Claude Opus 5.5 | $4 / $20 | ~$0.50 |

Optional extras, each about +$0.35 per meeting hour on Sonnet: the cleaned-up transcript (§4.5) and a full translation of the transcript, because both rewrite the whole transcript as output.

**Typical total, ElevenLabs Scribe v3 (with keyterms) + Claude Sonnet 5.5 (chosen):**
- Core: about **$0.50 per meeting hour (about 0.8 cents per minute)**
- With cleanup and translation: about **$1.20 per hour (about 2 cents per minute)**

| Volume | Core | With extras |
|---|---|---|
| 20 meeting-hours / month | ~$10 | ~$24 |
| 40 meeting-hours / month | ~$20 | ~$48 |
| 80 meeting-hours / month | ~$40 | ~$96 |

**Guardrail:** `budget.monthly_usd_alert` (default $50) warns admins in the dashboard. `budget.monthly_usd_hard_cap` (default off) pauses the optional extras first and never the core transcript. Each meeting stores its actual cost (audio minutes × rate, plus the tokens reported by the LLM API).

## 12. Phased rollout

**Stage 1: passive notetaker (this spec's scope)**
- Browser bot for **Google Meet and Microsoft Teams** (signed-in bot accounts), plus file upload
- Calendar invite detection for Google Calendar and Outlook (read-only)
- Record → 5-minute chunks → cloud AI transcription; names from the platform's speaker timeline (§5); manual rename
- fa/en/ar with per-segment language ID, original-language transcript
- AI notes and all §6.2 exports, with RTL-correct rendering
- Review-first email delivery to internal attendees

**Stage 2: broaden**
- Zoom, if needed (web bot, then Zoom SDK for per-participant audio)
- Post-meeting fetch (strategy C) via Microsoft Graph and the Google Meet REST API, for meetings the bot couldn't join
- Translations, per-recipient summary language
- In-room meeting support (uploads with better speaker separation)

**Stage 3: online**
- Streaming ASR with live captions and live notes
- Ask-the-meeting Q&A across past meetings (permission-aware)
- comms-monitor reads meeting outcomes, e.g. client issues raised verbally, as an additional observation channel

---

## 13. Open questions

1. ~~Which platforms?~~ **Decided:** Google Meet + Teams in Stage 1, Zoom optional in Stage 2. Still open: (a) Teams tenant policy on anonymous join, and whether IT can give the bot licensed Google Workspace and M365 accounts; (b) are there in-person meetings to record?
2. ~~Arabic variety?~~ **Decided:** all Khaliji dialects (§4.4.1). **Primary dialects decided: Omani, Emirati, Saudi, Qatari** (`default_locale: ar-OM`). Still open: (a) for Saudi speakers, which regions are most common (Najdi / Hijazi / Eastern)? (b) do Mehri/Jibbali or Shehhi speakers attend meetings (out of scope, but we need to know); (c) can staff who are native speakers of each dialect help write the reference transcripts?
3. ~~Consent model?~~ **Decided:** attendees admit or allow the bot, otherwise there is no recording (§3.4.1). Still open: (a) legal sign-off that admission plus the chat notice is enough, including for external attendees; (b) what happens to the partial recording on stop: `discard` (default) or `keep_until_stop`?
4. Retention periods for media, transcripts and notes.
5. ~~GPU / local transcription?~~ **Decided:** no local transcription. Record, cut into 5-minute chunks, send to a cloud AI (§4.1). Still open: (a) **Transcription provider chosen: ElevenLabs Scribe.** Still open: is Scribe approved for clinical audio (DPA, zero retention, region), or do sensitive meetings use Azure UAE? (b) is the keyword-based `sensitive` flag acceptable? (c) `after_meeting` or `rolling` sending?
6. Should external attendees ever receive exports automatically?
7. Which LLM is preferred for notes (Claude / GPT / Gemini), and which models are allowed to see clinical content?
8. Where should exports go besides email: a shared drive folder, the dashboard only, or a task tool for action items?
