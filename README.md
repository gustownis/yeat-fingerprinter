# Yeat Unreleased & Released Audio Fingerprinter (`yeat_fp`)

Self-hosted Shazam-style acoustic fingerprinter, Web GUI, CLI, HTTP API, Python library, and Discord bot for the **Unreleased** and **Released** tabs of the [Yeat Tracker](https://docs.google.com/spreadsheets/d/1FUzAZyTCgFTVxQ--qbCAS2bUk4dsAw6ASxwjURPHbyI/edit).

> **Note:** This website and tool were entirely vibecoded with AI (so-called "AI-slop"). Matches are best-effort acoustic fingerprints — double-check anything important directly on the Yeat Tracker. Huge thank you to the **Yeat Tracker editors** for maintaining the eras, notes, dates, OG filenames, and archive links.

![Yeat Fingerprinter Web GUI — YouTube Timeline Scan](docs/preview.png)

## Quick Start

Clone directly from [GitHub](https://github.com/gustownis/yeat-fingerprinter) — launchers automatically check for and pull updates from `origin/main` on startup.

### 1. Install requirements

- Python **3.10+**
- **`ffmpeg`** on `PATH`
  - Windows: `winget install Gyan.FFmpeg`
  - macOS: `brew install ffmpeg`
  - Linux (Debian/Ubuntu): `sudo apt-get install ffmpeg`
- Optional: `yt-dlp` on `PATH` for social links (TikTok, X, YouTube, Instagram, SoundCloud)

### 2. Clone and install

```bash
git clone https://github.com/gustownis/yeat-fingerprinter.git
cd yeat-fingerprinter
pip install -e ".[server]"
```

*(Add `.[all]` instead if you also want `mutagen` for bulk local album tagging via `index-local`.)*

### 3. Launch the Web GUI

Double-click a launcher in the repo root:

- **Windows**: `Start GUI.bat`
- **macOS**: `Start GUI.command`
- **Linux / macOS shell**: `./start-gui.sh`

Or launch manually:

```bash
python -m yeat_fp serve --host 127.0.0.1 --port 8787 --open
```

### 4. Set up the fingerprint database

1. Open the **Database** tab in the Web GUI (`http://localhost:8787`).
2. Either import a **`.db.xz`**, **`.zip`**, or raw **`.db`** snapshot file (drag-and-drop or paste a direct file URL), **or** click **Sync from Tracker Now** to index directly from the Yeat Tracker.
3. The server validates any imported archive before touching your active database, extracts it, and builds the fast memory-mapped CSR v2 index automatically.

Or import from the CLI:

```bash
python -m yeat_fp import-db yeat_snapshot.db.xz
# Also accepts .zip, raw .db, or a direct HTTP(S) URL
python -m yeat_fp import-db yeat_snapshot.zip
```

Importing over an existing database keeps the old one next to it as `fingerprints.db.bak` (only the latest backup is kept), and puts it back if the import fails. To undo an import, run `python -m yeat_fp import-db data/fingerprints.db.bak` with the app closed.

### Automatic updates

When cloned with `git clone`, `Start GUI.bat`, `Start GUI.command`, and `./start-gui.sh` automatically run `python -m yeat_fp update --startup` before starting the server (skipping safely if you are offline or have local uncommitted edits). You can also update from the **Update** chip in the Web GUI header when new commits land, or manually via:

```bash
python -m yeat_fp update --check-only
python -m yeat_fp update
```

Set `YEAT_FP_AUTO_UPDATE=0` in your environment or `.env` to disable automatic startup pulls. If you downloaded a ZIP instead of cloning with `git`, clone the repo once with `git clone` to get automatic updates.

### `.db.xz` vs `.zip` (and why not `.rar`)

- **`.db.xz` (smallest)**: LZMA2 compression — smallest snapshot size and supported natively by Python's standard library (`lzma`).
- **`.zip` (universal)**: supported natively on Windows, macOS, and Linux and by Python's standard library (`zipfile`). Use `--lzma` with `export-db` for smaller `.zip` files (7-Zip/modern tools) or keep default `--deflate` for universal built-in unzip.
- **`.rar`**: proprietary format without Python stdlib support; extract the `.db` file manually or use `.db.xz` / `.zip` instead.

### Exporting a snapshot for sharing (maintainers)

```bash
# Smallest snapshot archive (recommended)
python -m yeat_fp export-db yeat_snapshot.db.xz

# Universal zip archive (DEFLATE)
python -m yeat_fp export-db yeat_snapshot.zip

# Smaller zip archive (LZMA inside zip)
python -m yeat_fp export-db yeat_snapshot.zip --lzma
```

## Features

- **Listen with Mic (Shazam-style)**: capture live speaker audio straight from the browser (raw mono PCM with voice DSP disabled), probe progressively every few seconds, and snap to the match the instant it locks on.
- **Drag-and-drop / paste / URL identification**: drop audio or video anywhere in the window (no local file size limit — larger or longer files just take a bit longer to decode), paste a file or link (`Ctrl+V` / `Cmd+V`), jump to a start offset (`Start at` seconds/`mm:ss`, or `Identify from mm:ss`), or scan multi-song recordings with **Timeline mode**.
- **Inline URL previews**: pasted links expand right inside the query clip bar for YouTube, SoundCloud (including private `/s-` links), TikTok, Instagram, Streamable, Discord/direct audio and video, and `pillows.su`/`imgur.gg`, with a **Hide preview** / **Show preview** toggle.
- **Multiple-match switcher**: pill tabs with mini era artwork, `REL`/`UNREL` badges, and accuracy plus an overflow dropdown for additional candidates.
- **Full tracker metadata & era artwork**: artist, features, producers, alternate names, era cover, dates, OG filename (with copy button), full tracker notes, direct sheet row link, and categorized platform links.
- **Direct preview & download**: inline audio preview with match-timestamp scrubbing and one-click proxied downloads when a track has a `pillows.su` / `imgur.gg` link or a 1:1 leaked master / OG File export from the Unreleased sheet.
- **Database management & custom files**: import `.db.xz` / `.zip` / `.db` snapshots in the **Database** tab, or optionally attach your own local audio file (WAV, FLAC, MP3, etc.) to any live Yeat Tracker entry (including unlinked/missing rows).
- **CSR v2 Memory-mapped NumPy index**: compact `.uniq_hashes.npy` / `.offsets.npy` / `.track_t.npy` sidecar index delivers sub-40 ms warm lookups with hot-reload across concurrent API/bot requests.
- **Robust matching**: single-pass landmarking with multi-window offset consensus, `Released` vs sibling `OG`/`Demo` tie-breaking, query-only half-hop + bass pre-emphasis recovery, sped-up/slowed (`0.74x–1.32x`) fallback, and pitch-only (`±1..3` semitones) fallback.
- **Tracker filtering & sync**: fetches `Unreleased` (`gid=1241081326`) and `Released` (`gid=1617341558`), excludes non-Yeat tracks, promotes Unreleased `OG File`/master exports onto matching `Released` rows, upgrades replaced direct links cleanly, and prunes stale snippets once two full syncs in a row don't find them.

## Adding Your Own Audio Files or Syncing from Scratch

Prefer importing a pre-built snapshot first. If you want to add a missing, unlinked, or updated file yourself:

- **In the Web GUI**: go to **Database → Add Your Own File to a Tracker Entry**, search the live Yeat Tracker (Unreleased or Released), select the row, choose your local file, and click **Fingerprint & Add to Database**.
- **From the CLI**:

```bash
# Sync Unreleased (default), Released, or both directly from Google Sheets
python -m yeat_fp sync
python -m yeat_fp sync --tab released
python -m yeat_fp sync --tab all

# Index clean official local album rips matched to the Released sheet
python -m yeat_fp index-local "D:\music\Yeat - Lyfë (FLAC) [24-Bit 44.1-kHz]"
```

## CLI Reference

```bash
# Identify a clip, start at a timestamp (seconds or mm:ss), batch, URL, or full IG Live timeline
python -m yeat_fp identify path/to/snippet.mp3
python -m yeat_fp identify path/to/multi_snippets.mp4 --timestamp 1:30
python -m yeat_fp identify path/to/snippets/ -r
python -m yeat_fp identify path/to/ig_live.mp4 --timeline
python -m yeat_fp identify https://pillows.su/f/<file_id> --json

# Maintenance, diagnostics & search
python -m yeat_fp build-index
python -m yeat_fp optimize
python -m yeat_fp promote-og-files
python -m yeat_fp upgrade-previews --dry-run
python -m yeat_fp doctor
python -m yeat_fp search "flawless"
python -m yeat_fp failed
python -m yeat_fp stats
```

## HTTP API Server

Copy `.env.example` to `.env` if you want to customize defaults:

- `YEAT_FP_API_KEY`: require an `X-API-Key` header on `/identify`, `/stats`, and `/api/*`. The Web GUI prompts for it automatically when enabled.
- `YEAT_FP_MAX_UPLOAD_MB`: optional upload size limit in MB for `/identify` (blank = unlimited locally).
- `YEAT_FP_ALLOWED_ORIGINS`: comma-separated addresses, such as `http://yeat.lan`, that people open in the browser when a reverse proxy in front of the server changes the `Host` header. Without it the page's own requests are refused as cross-site.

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

1. Copy `.env.example` to `.env` and set `DISCORD_BOT_TOKEN` (and optional `DISCORD_LOG_CHANNEL_ID`).
2. Run `python -m yeat_fp bot --auto-sync-hours 12` (exposes `/identify`, `/timeline`, `Identify Song`, `/stats`, and `/sync`).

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

## Adapting for Another Artist's Tracker

Want to build a fingerprint database for a different artist with a similar Google Sheets tracker? Follow [docs/CUSTOM_TRACKER_GUIDE.md](docs/CUSTOM_TRACKER_GUIDE.md) for the exact config, parsing, cover art, host, and build steps.

## Troubleshooting

- **`ffmpeg` not found**: install `ffmpeg` and make sure it's on your `PATH`, then restart your terminal or launcher. Check with `python -m yeat_fp doctor`.
- **FastAPI / Uvicorn missing**: run `pip install -e ".[server]"` inside the repo folder.
- **Port already in use**: start on another port with `python -m yeat_fp serve --port 8790 --open` (or pass `--port 8790` to `Start GUI.bat` / `start-gui.sh`).
- **Large WAV / long recording feels slow**: local uploads have no file-size cap; FFmpeg decodes the full file straight to mono 11,025 Hz PCM, so large lossless files or Timeline mode simply take longer to finish.
- **RAR snapshot rejected**: extract the `.db` file from the `.rar` archive first, then import the `.db` file (or use a `.db.xz` / `.zip` snapshot).

## Credits & License

- Tracker data, eras, metadata, and archive links maintained by the **Yeat Tracker editors** ([Google Sheet](https://docs.google.com/spreadsheets/d/1FUzAZyTCgFTVxQ--qbCAS2bUk4dsAw6ASxwjURPHbyI/edit)).
- Built with AI assistance ("vibecoded") — see the first-visit notice and footer **About & Credits** link in the Web GUI.
- Code released under the [MIT License](LICENSE).
