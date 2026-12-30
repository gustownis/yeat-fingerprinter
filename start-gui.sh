#!/usr/bin/env sh
set -eu
cd "$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"

if [ -x .venv/bin/python ]; then
  PY_CMD=".venv/bin/python"
elif command -v python3 >/dev/null 2>&1 && python3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >/dev/null 2>&1; then
  PY_CMD="python3"
elif command -v python >/dev/null 2>&1 && python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >/dev/null 2>&1; then
  PY_CMD="python"
else
  echo "Python 3.10 or newer is required. Install Python 3.10+ and try again." >&2
  exit 1
fi

if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "Warning: ffmpeg was not found on PATH. The GUI will open, but identifying audio requires ffmpeg." >&2
fi

if [ "${YEAT_FP_AUTO_UPDATE:-1}" != "0" ]; then
  "$PY_CMD" -m yeat_fp update --startup || true
fi

exec "$PY_CMD" -m yeat_fp serve --open "$@"
