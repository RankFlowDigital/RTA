#!/usr/bin/env bash
# One-file setup + launcher (Linux/macOS equivalent of run.bat). "./run.sh setup" installs/verifies only.
set -u
cd "$(dirname "$0")"
MODE="${1:-}"
fail() { echo; echo "[ERROR] $1"; echo "Press Enter to close."; read -r; exit 1; }

PY=${PYTHON:-python3}
if [ ! -x .venv/bin/python ]; then
  "$PY" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null || fail "Python 3.11+ is required (found: $($PY --version 2>&1))."
  echo "[setup] Creating virtual environment..."
  "$PY" -m venv .venv || fail "Could not create the virtual environment."
fi
VPY=.venv/bin/python
NEED=0
[ -f .venv/requirements.stamp ] && cmp -s requirements.txt .venv/requirements.stamp || NEED=1
[ "$NEED" = 0 ] && { "$VPY" -c "import fastapi, uvicorn, sqlalchemy, jinja2, multipart, itsdangerous, apscheduler, openpyxl, dotenv" 2>/dev/null || NEED=1; }
if [ "$NEED" = 1 ]; then
  echo "[setup] Installing / updating dependencies..."
  "$VPY" -m pip install --upgrade pip >/dev/null 2>&1
  "$VPY" -m pip install -r requirements.txt || fail "Dependency installation failed (see pip output above)."
  "$VPY" -c "import fastapi, uvicorn, sqlalchemy, jinja2, multipart, itsdangerous, apscheduler, openpyxl, dotenv" || fail "A required package is still missing."
  cp requirements.txt .venv/requirements.stamp
  echo "[setup] Dependencies OK."
else
  echo "[ok] Dependencies already installed."
fi
[ -f .env ] || { cp .env.example .env; echo "[setup] Created .env from .env.example"; }
mkdir -p data exports/payroll exports/monthly exports/attendance backups logs
[ "$MODE" = "setup" ] && { echo "Setup complete. Run ./run.sh to start."; exit 0; }

HOST=$(grep -E '^HOST=' .env | cut -d= -f2); HOST=${HOST:-0.0.0.0}
PORT=$(grep -E '^PORT=' .env | cut -d= -f2); PORT=${PORT:-8000}
OPEN_BROWSER=$(grep -E '^OPEN_BROWSER=' .env | cut -d= -f2); OPEN_BROWSER=${OPEN_BROWSER:-true}
echo "Admin (this PC):  http://localhost:$PORT"
echo "Employees (LAN):  http://<this PC's LAN IP>:$PORT"
if [ "$OPEN_BROWSER" = "true" ]; then
  ( sleep 3; (command -v xdg-open >/dev/null && xdg-open "http://localhost:$PORT") || (command -v open >/dev/null && open "http://localhost:$PORT") ) >/dev/null 2>&1 &
fi
"$VPY" -m uvicorn app.main:app --host "$HOST" --port "$PORT"
RC=$?
[ "$RC" = 0 ] || fail "The application stopped with exit code $RC (see messages above; a busy port is the usual cause)."
