@echo off
title Yeat Fingerprinter GUI
cd /d "%~dp0"

set "PY_CMD="
where python >nul 2>nul
if not errorlevel 1 (
  python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
  if not errorlevel 1 set "PY_CMD=python"
)

if not defined PY_CMD (
  where py >nul 2>nul
  if not errorlevel 1 (
    py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
    if not errorlevel 1 set "PY_CMD=py -3"
  )
)

if not defined PY_CMD (
  echo Python 3.10 or newer is required. Install Python from https://www.python.org/downloads/
  echo Make sure to check "Add Python to PATH" during installation.
  pause
  exit /b 1
)

where ffmpeg >nul 2>nul
if errorlevel 1 (
  echo Warning: ffmpeg was not found on PATH. The GUI will open, but identifying audio requires ffmpeg.
  echo Install ffmpeg via winget: winget install Gyan.FFmpeg
  echo.
)

rem Keep everything below in one block. cmd loads a block whole, so the update can replace this file safely.
(
  if /I not "%YEAT_FP_AUTO_UPDATE%"=="0" %PY_CMD% -m yeat_fp update --startup

  %PY_CMD% -m yeat_fp serve --open %*
  if errorlevel 1 (
    echo.
    echo Yeat Fingerprinter GUI stopped with an error. Read the message above.
    echo If FastAPI or Uvicorn is missing, run: pip install -e ".[server]"
    pause
    exit /b 1
  )
  exit /b 0
)
