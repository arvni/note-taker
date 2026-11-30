#!/bin/sh
# Virtual screen + audio for the bots, then the CLI.
#
#   PulseAudio (user daemon) with null sinks: $MEETINGS_PULSE_SINK for a single
#   `meetings join`, plus <sink>_1 … <sink>_N for the bot pool's slots
#   (N = MEETINGS_BOT_SLOTS, keep it >= policy bot.pool_size). Each browser is
#   started with PULSE_SINK set to its own sink and ffmpeg records
#   <sink>.monitor, so calls never mix. Xvfb gives Chromium a real display
#   (headed, not headless); several browsers can share it.
set -eu
SINK="${MEETINGS_PULSE_SINK:-notetaker_sink}"

pulseaudio --daemonize=yes --exit-idle-time=-1 --disallow-exit --log-target=stderr >/dev/null 2>&1
for _ in 1 2 3 4 5 6 7 8 9 10; do pactl info >/dev/null 2>&1 && break; sleep 0.3; done
for name in "$SINK" $(seq -f "${SINK}_%g" 1 "${MEETINGS_BOT_SLOTS:-3}"); do
    pactl load-module module-null-sink sink_name="$name" \
        sink_properties=device.description="$name" rate=48000 channels=2 >/dev/null
done
pactl set-default-sink "$SINK"
# An idle sink is suspended by default and its monitor then yields no samples:
# quiet stretches would vanish from the recording and the audio clock would
# drift from the speaker timeline. Keep it running.
pactl unload-module module-suspend-on-idle >/dev/null 2>&1 || true

# A container *restart* keeps the writable layer, so a previous run's X lock and
# socket survive; Xvfb then refuses the display and exits, yet the plain
# "socket exists?" wait below is fooled by the stale socket and we start headless
# with no display. Clear both, then confirm Xvfb is actually serving, not just
# that a socket file is present.
DISP="${DISPLAY:-:99}"
rm -f "/tmp/.X${DISP#:}-lock" "/tmp/.X11-unix/X${DISP#:}" 2>/dev/null || true
Xvfb "$DISP" -screen 0 1280x720x24 -nolisten tcp >/dev/null 2>&1 &
xvfb_pid=$!
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
    kill -0 "$xvfb_pid" 2>/dev/null && [ -S "/tmp/.X11-unix/X${DISP#:}" ] && break
    sleep 0.3
done
if ! kill -0 "$xvfb_pid" 2>/dev/null; then
    echo "bot-entrypoint: Xvfb failed to start on $DISP" >&2
    exit 1
fi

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
