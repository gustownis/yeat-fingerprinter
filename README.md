# Yeat Unreleased Audio Fingerprinter (`yeat_fp`)

Shazam-style acoustic fingerprinting, CLI, library API, and Discord bot for the **Unreleased** tab of the Yeat Tracker Google Sheet.

## Features

- **Sheet filtering & snippet grouping**: fetches the `Unreleased` tab (`gid=1241081326`), keeps `Full`, `OG File`, `Edited`, `Partial`, `Snippet`, and `Tagged` tracks, excludes non-Yeat tracks (other artists' solo demos, reference tracks, and tracks where Yeat is only credited as producer), formats untitled `???` rows using their alt names (e.g. `??? (Eyes Closed)`), and groups multiple snippet/audio links on the same sheet row under one song while keeping separate versions (`[V1]`, `[V2]`) distinct.
- **Direct API downloads**: resolves `pillows.su/f/<id>` via `https://api.pillows.su/api/get/<id>` (~1.0–1.7 MB Opus stream, ideal at the 11,025 Hz fingerprinting rate), with automatic fallback to `https://api.pillows.su/api/download/<id>` and `imgur.gg` mirrors. Pass `--raw` on `sync` to prefer `/api/download/<id>` first.
- **Fast progressive + sliding-window search**: checks the first 14 seconds immediately, and scans 20-second sliding windows up to 90 seconds if a clip starts with silence or talking (e.g. IG Lives).
- **Sped-up / slowed fallback**: automatically searches playback speeds (`0.82x–1.24x`) when normal speed finds no match.
- **Social link support**: `identify` handles local audio/video files, `pillows.su`, `imgur.gg`, direct URLs, and social links (TikTok, X, YouTube, Instagram, SoundCloud) when `yt-dlp` is installed on `PATH`.
- **Accuracy percentage & Sheet deep links**: every match includes a calibrated `0–100%` accuracy score and a direct Google Sheets URL jumping straight to the song's row.

## Requirements

- Python 3.10+
- `ffmpeg` available on `PATH`
- Optional: `yt-dlp` on `PATH` for TikTok / X / YouTube / Instagram / SoundCloud links

```powershell
pip install -e .
```

## CLI Usage

```powershell
# 1. Build or incrementally update the local fingerprint database
python -m yeat_fp sync

# Optional: prefer original files from /api/download/{id} and keep audio files
python -m yeat_fp sync --raw --keep-audio audio_cache

# 2. Identify a local audio/video clip or URL
python -m yeat_fp identify path\to\snippet.mp3
python -m yeat_fp identify https://pillows.su/f/<file_id> --json

# 3. Inspect database statistics
python -m yeat_fp stats
```

## Discord Bot Setup

1. Copy `.env.example` to `.env` and set `DISCORD_BOT_TOKEN` (and optionally `DISCORD_GUILD_ID` for instant command registration).
2. Invite the bot with `bot` and `applications.commands` scopes.
3. Run:

```powershell
python -m yeat_fp bot --auto-sync-hours 12
```

Commands included:
- `/identify [file] [url]` — identify an uploaded audio/video clip (up to 50 MB) or URL.
- **Apps -> Identify Song** — right-click context menu on any Discord message with an audio/video attachment or link.
- `/stats` — show indexed track count, landmark count, and DB size.
- `/sync` — administrator-only incremental sheet update.

## Bot Developer Integration Guide

### Option 1: Drop-in `discord.py` Cog (1 line)

```python
from yeat_fp.bot import YeatIdentifyCog

# Inside your bot's setup_hook():
await bot.add_cog(YeatIdentifyCog(bot, "data/fingerprints.db", auto_sync_hours=12))
```

### Option 2: Direct Python API

```python
import asyncio
from yeat_fp import YeatFingerprinter

fp = YeatFingerprinter("data/fingerprints.db")

# Inside an async Discord command handler:
raw_bytes = await attachment.read()
result = await asyncio.to_thread(fp.identify_bytes, raw_bytes, suffix=".mp3")

if result.matched and result.best:
    print(
        result.best.name,
        result.best.era,
        f"{result.best.accuracy_pct}%",
        result.best.primary_url,
        result.best.sheet_url,
    )
```

Or from a URL (`pillows.su`, `imgur.gg`, Discord CDN, or social link via `yt-dlp`):

```python
result = await fp.identify_url(url)
```
