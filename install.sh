#!/usr/bin/env sh
set -eu
PYTHON="${PYTHON:-python3}"
if [ ! -d .venv ]; then "$PYTHON" -m venv .venv; fi
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e .
if [ ! -f .env ]; then cap init; fi
printf '\nInstallation complete.\nStart with: . .venv/bin/activate && cap serve\nThen open: http://127.0.0.1:8000/setup\nAdmin key: '
cat .cap-admin-key
