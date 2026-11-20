# syntax=docker/dockerfile:1
#
# Meeting notetaker images (spec §11). One file, two targets:
#
#   app  meetings-web / meetings-worker: pipeline, exports (WeasyPrint + fonts), web
#   bot  meetings-bot: app + Chromium (headed, under Xvfb) + PulseAudio
#
#   docker build -f notetaker/docker/Dockerfile --target app -t notetaker:app notetaker
#   docker build -f notetaker/docker/Dockerfile --target bot -t notetaker:bot notetaker
#
# Secrets never enter a layer: .env is in .dockerignore and arrives via compose.

ARG PYTHON=3.12-slim-trixie

# ---------------------------------------------------------------- build venv
FROM python:${PYTHON} AS builder
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1 PIP_ROOT_USER_ACTION=ignore
ARG EXTRAS=meetings
WORKDIR /build
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
COPY pyproject.toml ./
COPY src/ ./src/
RUN pip install ".[${EXTRAS}]"

# ----------------------------------------------------------------------- app
FROM python:${PYTHON} AS app
LABEL org.opencontainers.image.title="meetings" \
      org.opencontainers.image.description="Consent-first meeting notetaker: pipeline, exports, review pages."
ENV PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    MEETINGS_DATABASE_URL="sqlite:////app/data/meetings.db" \
    MEETINGS_POLICY_FILE="/app/config/policy.yml" \
    MEETINGS_MEDIA_DIR="/app/data/media" \
    MEETINGS_BOT_PROFILES_DIR="/app/profiles"

# ffmpeg: chunking/normalising. pango/harfbuzz: WeasyPrint shaping for fa/ar.
# Fonts named in the export templates: Vazirmatn (fa), Noto Naskh Arabic, Noto Sans.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ffmpeg libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz0b libharfbuzz-subset0 \
      fonts-vazirmatn fonts-noto-core fontconfig \
 && rm -rf /var/lib/apt/lists/* \
 && fc-cache -f

RUN groupadd --system --gid 10002 meetings \
 && useradd --system --uid 10002 --gid meetings --create-home --home-dir /home/meetings meetings
COPY --from=builder /opt/venv /opt/venv
WORKDIR /app
COPY config/ /app/config/
COPY docker/entrypoint.sh /usr/local/bin/meetings-entrypoint
RUN chmod +x /usr/local/bin/meetings-entrypoint \
 && mkdir -p /app/data /app/profiles && chown -R meetings:meetings /app/data /app/profiles \
 && groupadd --gid 10010 recordings && usermod -aG recordings meetings \
 && mkdir -p /app/recordings && chown 10001:recordings /app/recordings && chmod 2775 /app/recordings
USER meetings
EXPOSE 8001
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8001/health', timeout=4).status == 200 else 1)"
ENTRYPOINT ["meetings-entrypoint"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8001"]

# ----------------------------------------------------------------------- bot
FROM app AS bot
USER root
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright \
    MEETINGS_BOT_HEADLESS=false \
    DISPLAY=:99
# Xvfb: Meet/Teams get a real (virtual) screen, not --headless.
# PulseAudio: the browser plays call audio into a null sink that ffmpeg records.
RUN apt-get update \
 && apt-get install -y --no-install-recommends xvfb pulseaudio pulseaudio-utils procps x11vnc \
 && playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/* \
 && chmod -R a+rX /opt/ms-playwright
COPY docker/bot-entrypoint.sh /usr/local/bin/bot-entrypoint
RUN chmod +x /usr/local/bin/bot-entrypoint
USER meetings
HEALTHCHECK NONE
ENTRYPOINT ["bot-entrypoint"]
CMD ["--help"]
