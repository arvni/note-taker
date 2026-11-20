#!/bin/sh
# Schema first (CREATE TABLE IF NOT EXISTS: safe from every container), then
# exec so the CLI is PID 1 and gets SIGTERM directly.
set -eu
if [ "${MEETINGS_SKIP_INIT_DB:-0}" != "1" ]; then
    meetings init-db >/dev/null
fi
case "${1:-}" in
    python|pytest|sh|bash) exec "$@" ;;   # tests / debugging
    *) exec meetings "$@" ;;
esac
