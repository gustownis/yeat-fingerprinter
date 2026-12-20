# Yeat Unreleased & Released Audio Fingerprinter (`yeat_fp`)

Shazam-style acoustic fingerprinting, CLI, HTTP API, Python library, and Discord bot for the **Unreleased** and **Released** tabs of the Yeat Tracker Google Sheet.

## Features

- **Tracker filtering & snippet grouping**: fetches `Unreleased` (`gid=1241081326`: `Full`, `OG File`, `Edited`, `Partial`, `Snippet`, `Tagged`) and `Released` (`gid=1617341558`), excludes non-Yeat tracks (other artists' solo demos, reference tracks, and tracks only produced by Yeat), automatically promotes `Unreleased` `OG File`/master exports onto matching `Released` rows, formats untitled `???` rows with alt names (`??? (Eyes Closed)`), groups multiple links per row under one song, and prunes old snippets automatically during `sync` once a full leak replaces them on the sheet.
- **Direct API downloads & preview rescue**: resolves `pillows.su/f/<id>` via `https://api.pillows.su/api/get/<id>` (~1.0–1.7 MB Opus stream), with automatic fallback to `https://api.pillows.su/api/download/<id>` and `imgur.gg` mirrors (or `--raw` to prefer `/api/download/<id>` first), plus `yt-dlp` for SoundCloud/YouTube `Released` entries and `upgrade-previews` for replacing 30-second SoundCloud Go+ previews via guarded YouTube Official Audio lookup.
- **CSR v2 Memory-mapped NumPy index**: compact sidecar `.uniq_hashes.npy` / `.offsets.npy` / `.track_t.npy` index (`build-index` / `optimize`) with `uint32` key sorting & sparse smoothing delivers sub-40 ms vectorized warm lookups with hot-reload across concurrent API/bot queries.
- **Robust matching**: single-pass landmarking with multi-window offset consensus, `Released` vs sibling `OG`/`Demo` tie-breaking, query-only half-hop + bass pre-emphasis recovery, peak-space speed-gated `--timeline` multi-song scanning with gap merging, sped-up/slowed (`0.82x–1.24x`) fallback, and pitch-only (`±1..3` semitones) fallback.
- **Social link queries**: `identify` handles local audio/video files, `pillows.su`, `imgur.gg`, direct URLs, and social links (TikTok, X, YouTube, Instagram, SoundCloud) when `yt-dlp` is on `PATH`.
- **Snapshot export/import**: share a compressed `.db.xz` snapshot (`export-db` / `import-db`) instead of re-downloading thousands of files.

## Requirements

- Python 3.10+
- `ffmpeg` on `PATH`
- Optional: `yt-dlp` on `PATH` for social links and SoundCloud/YouTube `Released` rows

```powershell
pip install -e ".[server]"
```

## CLI Usage

```powershell
# 1. Sync Unreleased (default), Released, or both
python -m yeat_fp sync
python -m yeat_fp sync --tab released
python -m yeat_fp sync --tab all

# Index clean local official rips (excluding custom masters) matched to Released sheet
python -m yeat_fp index-local "D:\music\Yeat - Lyfë (FLAC) [24-Bit 44.1-kHz]"

# Build/rebuild fast CSR v2 mmap index manually, vacuum DB, promote OG files, or upgrade 30s previews
python -m yeat_fp build-index
python -m yeat_fp optimize
python -m yeat_fp promote-og-files
python -m yeat_fp upgrade-previews --dry-run
python -m yeat_fp upgrade-previews --include-unlinked

# 2. Identify a clip, multiple files/folder (batch), URL, or full IG Live timeline
python -m yeat_fp identify path\to\snippet.mp3
python -m yeat_fp identify path\to\snippets\ -r
python -m yeat_fp identify path\to\ig_live.mp4 --timeline
python -m yeat_fp identify https://pillows.su/f/<file_id> --json

# 3. Diagnostics, search, failed tracks, stats & compressed snapshot sharing
python -m yeat_fp doctor
python -m yeat_fp search "flawless"
python -m yeat_fp failed
python -m yeat_fp stats
python -m yeat_fp export-db yeat_snapshot.db.xz
python -m yeat_fp import-db yeat_snapshot.db.xz
```

## Self-Hosted Web GUI & HTTP API Server

Double-click a launcher in the repo root (or run `serve --open`):

- **Windows**: `Start GUI.bat`
- **macOS**: `Start GUI.command`
- **Linux / macOS shell**: `./start-gui.sh`

Or launch manually from the terminal:

```powershell
python -m yeat_fp serve --host 127.0.0.1 --port 8787 --open
```

The Web GUI (`http://127.0.0.1:8787`) provides:

- **Drag-and-drop / paste / URL identification**: drop audio or video anywhere in the window, paste a file or link (`Ctrl+V`), or scan multi-song recordings with Timeline mode.
- **Multiple-match switcher**: pill tabs (with mini era artwork, `REL`/`UNREL` badges, and accuracy) plus a dropdown for lower-confidence candidates so you can inspect every version side by side.
- **Full tracker metadata & era artwork**: artist, features, producers, alternate names, era cover, dates, OG filename (with copy button), full tracker notes, direct row jump link, and categorized platform links.
- **Direct preview & download**: inline audio preview with match timestamp scrubbing and one-click proxied downloads when the matched track has a `pillows.su` / `imgur.gg` link or a 1:1 leaked master / OG File export from the Unreleased sheet.
- **Tracker search**: instant search across indexed `Unreleased` and `Released` rows.

Set `YEAT_FP_API_KEY` (or pass `--api-key`) to require an `X-API-Key` header on `/identify`, `/stats`, and `/api/*`. The GUI will prompt for the key when auth is enabled.

Example request from JavaScript (`node` / `discord.js`):

```js
const form = new FormData();
form.append("url", attachmentUrl); // or Blob/File in "file"
const res = await fetch("http://127.0.0.1:8787/identify", { method: "POST", body: form });
const data = await res.json();
if (data.matched) {
  console.log(data.best.name, data.best.era, `${data.best.accuracy_pct}%`, data.best.sheet_url);
}
```

## Discord Bot Setup & Python Integration

1. Copy `.env.example` to `.env` and set `DISCORD_BOT_TOKEN` (and optional `DISCORD_LOG_CHANNEL_ID` to log newly added/pruned tracks to an admin log channel after sync).
2. Run `python -m yeat_fp bot --auto-sync-hours 12` (exposes `/identify`, `/timeline`, `Identify Song` context menu, `/stats`, and `/sync`).

Drop-in Cog for an existing `discord.py` bot:

```python
from yeat_fp.bot import YeatIdentifyCog

await bot.add_cog(YeatIdentifyCog(bot, "data/fingerprints.db", auto_sync_hours=12))
```

Direct Python library usage:

```python
import asyncio
from yeat_fp import YeatFingerprinter

fp = YeatFingerprinter("data/fingerprints.db")
result = await asyncio.to_thread(fp.identify_bytes, await attachment.read(), suffix=".mp3")
if result.matched and result.best:
    print(result.best.name, f"{result.best.accuracy_pct}%", result.best.primary_url, result.best.sheet_url)
```
