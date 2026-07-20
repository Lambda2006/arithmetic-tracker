#!/usr/bin/env bash
# Arithmetic Tracker — one-command start (macOS / Linux)
set -e
cd "$(dirname "$0")"

[ -f .env ] || cp .env.example .env

if ! grep -Eq '^ANTHROPIC_API_KEY=.+' .env; then
  echo
  echo "  Open .env and paste your ANTHROPIC_API_KEY after the = sign,"
  echo "  save it, then run this script again."
  echo
  exit 1
fi

if [ ! -d .venv ]; then
  echo "Creating virtual environment..."
  python3 -m venv .venv
fi
source .venv/bin/activate

echo "Installing dependencies (first run only)..."
pip install -q -r requirements.txt

echo
echo "  Arithmetic Tracker running — open  http://127.0.0.1:8000"
echo "  Press Ctrl+C to stop."
echo
python3 server.py
