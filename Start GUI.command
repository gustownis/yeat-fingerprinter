#!/bin/bash
cd "$(dirname "$0")" || exit 1

echo "=================================="
echo "  Starting Yeat Fingerprinter GUI"
echo "=================================="
echo

PY_CMD=""
if command -v python3 >/dev/null 2>&1 && python3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >/dev/null 2>&1; then
  PY_CMD="python3"
elif command -v python >/dev/null 2>&1 && python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >/dev/null 2>&1; then
  PY_CMD="python"
fi

if [ -z "$PY_CMD" ]; then
  echo "Python 3.10 or newer is required."
  echo "Install Python from https://www.python.org/downloads/"
  echo
  read -r -p "Press Return to close this window..."
  exit 1
fi

if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "Warning: ffmpeg was not found on PATH. The GUI will open, but identifying audio requires ffmpeg."
  echo "Install ffmpeg on macOS with: brew install ffmpeg"
  echo
fi

if [ "${YEAT_FP_AUTO_UPDATE:-1}" != "0" ]; then
  "$PY_CMD" -m yeat_fp update --startup || true
fi

"$PY_CMD" -m yeat_fp serve --open "$@"
status=$?
echo
if [ "$status" -ne 0 ]; then
  echo "Yeat Fingerprinter GUI stopped with an error (exit code $status)."
  echo 'If FastAPI or Uvicorn is missing, run: pip install -e ".[server]"'
  read -r -p "Press Return to close this window..."
fi
