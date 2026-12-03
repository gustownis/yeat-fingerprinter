# Yeat Unreleased Audio Fingerprinter (`yeat_fp`)

Shazam-style acoustic fingerprinting, CLI, library API, and Discord bot for the **Unreleased** tab of the Yeat Tracker Google Sheet.

## What It Indexes

- **Sheet tab**: `Unreleased` (`gid=1241081326`) fetched via Google Sheets CSV export.
- **Availability filter**: keeps only rows where `Available Length` is `Full`, `OG File`, or `Edited`.
- **Yeat-vocals filter**: excludes tracks without Yeat vocals (other artists' solo versions, reference tracks, and tracks where Yeat is only credited as a producer), while keeping solo Yeat tracks, Yeat collaborations, and tracks featuring Yeat.
- **Download resolution**:
  - `pillows.su/f/<id>` -> downloads the lightweight Opus stream from `https://api.pillows.su/api/get/<id>` (~1.0–1.7 MB per song, acoustically identical at the 11,025 Hz fingerprinting rate), with automatic fallback to `https://api.pillows.su/api/download/<id>` and any `imgur.gg` mirror on the row.
  - Pass `--raw` on `sync` to prefer `https://api.pillows.su/api/download/<id>` (original WAV/MP3 files) first.
  - `imgur.gg/f/<code>`-only rows resolve their direct CDN media URL automatically.

## Requirements

- Python 3.10+
- `ffmpeg` available on `PATH`

```powershell
pip install -e .
```

## CLI Usage

```powershell
# 1. Build or incrementally update the local fingerprint database
python -m yeat_fp sync

# Optional: prefer original files from /api/download/{id} and keep audio files
python -m yeat_fp sync --raw --keep-audio audio_cache

# 2. Identify a local audio/video clip or a URL (pillows.su, imgur.gg, direct audio URL)
python -m yeat_fp identify path/to/snippet.mp3
python -m yeat_fp identify https://pillows.su/f/<file_id> --json

# 3. Inspect database statistics
python -m yeat_fp stats
```

## Discord Bot Setup

1. Copy `.env.example` to `.env` and set `DISCORD_BOT_TOKEN` (and optionally `DISCORD_GUILD_ID` for instant command registration).
2. Invite the bot with `bot` and `applications.commands` scopes.
3. Run:

```powershell
python -m yeat_fp bot
```

Commands included:
- `/identify [file] [url]` — identify an uploaded audio/video clip (up to 50 MB) or link.
- **Apps -> Identify Song** — right-click context menu on any Discord message with an audio/video attachment or link.
- `/stats` — show indexed track count, landmark count, and DB size.
- `/sync` — administrator-only incremental sheet update.

## Bot Developer Integration Guide

Another Python/Discord bot can embed the fingerprinter directly in a few lines:

```python
import asyncio
from yeat_fp import YeatFingerprinter

fp = YeatFingerprinter("data/fingerprints.db")

# Inside an async Discord command handler:
raw_bytes = await attachment.read()
result = await asyncio.to_thread(fp.identify_bytes, raw_bytes, suffix=".mp3")

if result.matched and result.best:
    print(result.best.name, result.best.era, result.best.match_time_sec, result.best.primary_url)
```

Or from a URL (`pillows.su`, `imgur.gg`, or Discord CDN attachment URL):

```python
result = await fp.identify_url(url)
```
