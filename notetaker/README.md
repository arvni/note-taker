# Notetaker (Python service)

fathom's in-house recording source: joins Google Meet (Teams next) **only with
the attendees' consent**, records, sends 5-minute chunks to ElevenLabs Scribe,
names speakers from the platform's active-speaker timeline, writes notes with
Claude, and renders exports (txt, md, srt, vtt, json, csv, docx, pdf) with
correct Persian/Arabic right-to-left text.

Spec and plan: [`../docs/notetaker/`](../docs/notetaker/).

```bash
cd notetaker
python3 -m venv .venv && .venv/bin/pip install -e ".[meetings,postgres,dev]"
cp .env.example .env            # MEETINGS_SCRIBE__API_KEY, MEETINGS_ANTHROPIC__API_KEY
.venv/bin/playwright install chromium
.venv/bin/pytest -q             # macOS: DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib for WeasyPrint
```

Bot image (headed Chromium + Xvfb + PulseAudio), and its real-audio test:

```bash
docker build -f docker/Dockerfile --target bot --build-arg EXTRAS=meetings,dev -t notetaker:bot-test .
docker run --rm -v "$PWD/tests:/app/tests:ro" -e MEETINGS_IN_BOT_CONTAINER=1 \
  notetaker:bot-test pytest -q /app/tests/meetings/test_bot_container.py
```
