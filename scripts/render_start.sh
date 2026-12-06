#!/usr/bin/env bash
# Render start step.
#
# Demo/free mode (default in render.yaml):
#   - optionally seeds Junction A;
#   - runs one supervised traffic worker inside the same container;
#   - serves the app with Gunicorn on Render's $PORT.
#
# Production mode:
#   - set RUN_WORKER_IN_WEB=0 on the web service;
#   - create a separate Render Background Worker with:
#       python manage.py run_traffic_worker --interval 1
#   - scale the web service beyond one process.
#
# The worker is a separate OS process, never a request handler, so no HTTP
# request sleeps or advances timers.
set -euo pipefail

cd "$(dirname "$0")/.."

worker_pid=""
gunicorn_pid=""

cleanup() {
  status=$?
  trap - EXIT INT TERM

  if [ -n "$worker_pid" ]; then
    kill "$worker_pid" 2>/dev/null || true
    pkill -P "$worker_pid" 2>/dev/null || true
  fi
  if [ -n "$gunicorn_pid" ]; then
    kill "$gunicorn_pid" 2>/dev/null || true
  fi
  wait 2>/dev/null || true
  exit "$status"
}
trap cleanup EXIT INT TERM

if [ "${SEED_DEMO:-0}" = "1" ]; then
  echo "Seeding demo junction (idempotent)..."
  python manage.py seed_demo
fi

if [ "${RUN_WORKER_IN_WEB:-0}" = "1" ]; then
  echo "Starting embedded traffic worker (demo mode)..."
  (
    while true; do
      python manage.py run_traffic_worker --interval "${WORKER_INTERVAL:-1}" || true
      echo "Traffic worker exited; restarting in 2s..." >&2
      sleep 2
    done
  ) &
  worker_pid=$!
fi

echo "Starting Gunicorn on port ${PORT:-8000}..."
gunicorn config.wsgi:application \
  --bind "0.0.0.0:${PORT:-8000}" \
  --workers "${WEB_CONCURRENCY:-1}" \
  --threads "${WEB_THREADS:-4}" \
  --timeout "${GUNICORN_TIMEOUT:-120}" \
  --access-logfile - \
  --error-logfile - &
gunicorn_pid=$!

wait "$gunicorn_pid"
