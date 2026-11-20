#!/bin/sh
# One meeting per container run: virtual screen + audio, then the CLI.
#
#   PulseAudio (user daemon) with a null sink named $MEETINGS_PULSE_SINK; the
#   browser is started with PULSE_SINK pointing at it, ffmpeg records
#   <sink>.monitor. Xvfb gives Chromium a real display (headed, not headless).
set -eu
SINK="${MEETINGS_PULSE_SINK:-notetaker_sink}"

pulseaudio --daemonize=yes --exit-idle-time=-1 --disallow-exit --log-target=stderr >/dev/null 2>&1
for _ in 1 2 3 4 5 6 7 8 9 10; do pactl info >/dev/null 2>&1 && break; sleep 0.3; done
pactl load-module module-null-sink sink_name="$SINK" \
    sink_properties=device.description=Notetaker rate=48000 channels=2 >/dev/null
pactl set-default-sink "$SINK"
# An idle sink is suspended by default and its monitor then yields no samples:
# quiet stretches would vanish from the recording and the audio clock would
# drift from the speaker timeline. Keep it running.
pactl unload-module module-suspend-on-idle >/dev/null 2>&1 || true

Xvfb "${DISPLAY:-:99}" -screen 0 1280x720x24 -nolisten tcp >/dev/null 2>&1 &
for _ in 1 2 3 4 5 6 7 8 9 10; do [ -e "/tmp/.X11-unix/X${DISPLAY#:}" ] && break; sleep 0.3; done

# Optional VNC view of the virtual screen, only for signing the bot account in
# (`meetings bot-login`). Requires a password; publish the port on 127.0.0.1.
if [ "${MEETINGS_VNC:-0}" = "1" ]; then
    : "${MEETINGS_VNC_PASSWORD:?set MEETINGS_VNC_PASSWORD to use VNC}"
    x11vnc -display "${DISPLAY:-:99}" -rfbport 5900 -passwd "$MEETINGS_VNC_PASSWORD" \
        -forever -shared -quiet -bg >/dev/null 2>&1
fi

if [ "${MEETINGS_SKIP_INIT_DB:-0}" != "1" ]; then
    meetings init-db >/dev/null
fi
case "${1:-}" in
    python|pytest|sh|bash) exec "$@" ;;   # tests / debugging
    *) exec meetings "$@" ;;
esac
