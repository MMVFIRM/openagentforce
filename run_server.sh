#!/usr/bin/env sh
set -eu
if [ ! -f .env ]; then
  echo "Missing .env. Run: cap init" >&2
  exit 1
fi
exec uvicorn cap.app:app --host "${CAP_HOST:-127.0.0.1}" --port "${CAP_PORT:-8000}"
