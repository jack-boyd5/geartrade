#!/usr/bin/env bash
# Start GearTrade on your Mac.  Usage:  ./start.sh
#
# Needs Python 3 and a local PostgreSQL (easiest: Postgres.app from
# https://postgresapp.com, then click "Initialize"). Set DATABASE_URL yourself
# to use a different database.
set -euo pipefail
cd "$(dirname "$0")"

# Postgres.app puts its tools here; add them to PATH if present
for d in /Applications/Postgres.app/Contents/Versions/latest/bin /opt/homebrew/bin /usr/local/bin; do
  [ -d "$d" ] && PATH="$d:$PATH"
done

if [ -z "${DATABASE_URL:-}" ]; then
  if ! command -v createdb >/dev/null 2>&1; then
    echo "PostgreSQL isn't installed. Install Postgres.app (https://postgresapp.com),"
    echo "open it, click Initialize, then run ./start.sh again."
    exit 1
  fi
  createdb geartrade 2>/dev/null && echo "Created local database 'geartrade'" || true
  export DATABASE_URL="postgresql://localhost/geartrade"
fi

if [ ! -d .venv ]; then
  echo "Setting up Python environment (first run only)..."
  python3 -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate
pip install -q -r requirements.txt

python seed.py
echo
echo "GearTrade is running:"
echo "  App:              http://localhost:8000"
echo "  Dealer dashboard: http://localhost:8000/dealer"
echo "  API docs:         http://localhost:8000/docs"
echo "  Sample login:     alexracing / password123"
echo "Press Ctrl+C to stop."
exec uvicorn api_backend:app --host 127.0.0.1 --port "${PORT:-8000}" --reload
