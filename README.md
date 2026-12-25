# Yeat fingerprinter (`yeat_fp`)

Shazam for the [Yeat Tracker](https://docs.google.com/spreadsheets/d/1FUzAZyTCgFTVxQ--qbCAS2bUk4dsAw6ASxwjURPHbyI/edit). Give it a clip and it tells you which song from the **Unreleased** or **Released** tab it is. You host it yourself, and you can use it through a web GUI, the command line, an HTTP API, a Python library or a Discord bot.

> **Note:** This website and tool were entirely vibecoded with AI (so-called "AI-slop"). It can get matches wrong, so double-check anything important on the Yeat Tracker itself. Huge thank you to the **Yeat Tracker editors** for maintaining the eras, notes, dates, OG filenames, and archive links.

![Yeat Fingerprinter web GUI scanning a YouTube video in Timeline mode](docs/preview.png)

## Quick start

### 1. Install requirements

- Python **3.10+**
- **`ffmpeg`** on `PATH`
  - Windows: `winget install Gyan.FFmpeg`
  - macOS: `brew install ffmpeg`
  - Linux (Debian/Ubuntu): `sudo apt-get install ffmpeg`
- Optional: `yt-dlp` on `PATH`, for links from social sites (TikTok, X, YouTube, Instagram, SoundCloud)

### 2. Clone and install

```bash
git clone https://github.com/gustownis/yeat-fingerprinter.git
cd yeat-fingerprinter
pip install -e ".[server]"
```

Use `.[all]` instead of `.[server]` if you plan to index your own album rips with `index-local`. It adds `mutagen`, which reads their tags.

### 3. Start the web GUI

Double-click a launcher in the repo root:

- **Windows**: `Start GUI.bat`
- **macOS**: `Start GUI.command`
- **Linux / macOS shell**: `./start-gui.sh`

Or start it from a terminal:

```bash
python -m yeat_fp serve --host 127.0.0.1 --port 8787 --open
```

### 4. Set up the fingerprint database

1. Open the **Database** tab in the web GUI (`http://localhost:8787`).
2. Import a snapshot (`.db.xz`, `.zip` or plain `.db`) by dropping the file in or pasting a direct link to it. If you don't have one, click **Sync from Tracker Now** to build the database from the Yeat Tracker.

The server checks a snapshot before it touches your current database, then unpacks it and builds the search index for you.

You can also import from the command line:

```bash
python -m yeat_fp import-db yeat_snapshot.db.xz
# Also accepts .zip, raw .db, or a direct HTTP(S) URL
python -m yeat_fp import-db yeat_snapshot.zip
```

Importing over an existing database keeps the old one next to it as `fingerprints.db.bak` (only the latest backup is kept), and puts it back if the import fails. To undo an import, run `python -m yeat_fp import-db data/fingerprints.db.bak` with the app closed.

### Automatic updates

If you cloned the repo with `git clone`, the launchers pull new commits from `origin/main` before starting the server. They skip this when you are offline or have uncommitted edits. If an update comes out while the app is open, an **Update** chip appears in the web GUI header. To update by hand:

```bash
python -m yeat_fp update --check-only
python -m yeat_fp update
```

To turn off the update at startup, set `YEAT_FP_AUTO_UPDATE=0` in your environment or `.env`. A copy downloaded as a ZIP can't update itself, so clone the repo if you want updates.

### Which snapshot format to use

`.db.xz` is the smallest. `.zip` is bigger, but Windows, macOS and Linux can all open it without extra software. `export-db --lzma` makes a smaller `.zip`, which needs 7-Zip or another modern tool to unpack by hand.

`.rar` isn't supported because Python can't read it without extra software. Extract the `.db` file and import that.

### Exporting a snapshot to share

```bash
# Smallest snapshot archive (recommended)
python -m yeat_fp export-db yeat_snapshot.db.xz

# Universal zip archive (DEFLATE)
python -m yeat_fp export-db yeat_snapshot.zip

# Smaller zip archive (LZMA inside zip)
python -m yeat_fp export-db yeat_snapshot.zip --lzma
```

## Features

### Identifying songs

- Listen through the microphone. The browser sends audio every few seconds and stops as soon as there is a match.
- Drop an audio or video file anywhere in the window, or paste a file or link with `Ctrl+V` / `Cmd+V`. There is no file size limit when you run it locally, but long files take longer to decode.
- Start partway through a file with `Start at` (seconds or `mm:ss`) or `Identify from mm:ss`.
- Use **Timeline mode** for recordings with several songs in them.
- Pasted links show a preview you can hide. This works for YouTube, SoundCloud (including private `/s-` links), TikTok, Instagram, Streamable, Discord and other direct audio or video links, `pillows.su` and `imgur.gg`.
- Sped-up and slowed clips (`0.74x–1.32x`) can still match, and so can clips with only the pitch shifted, by up to 3 semitones either way.

### Results

- Each result shows what the tracker has on the song: artist, features, producers, alternate names, era and cover, dates, OG filename, notes, platform links and a link to its row in the sheet.
- When more than one song fits, you can switch between the candidates. Each has its era artwork, a `REL` or `UNREL` badge and an accuracy figure.
- You can play a track from the matched timestamp or download it if it has a `pillows.su` / `imgur.gg` link, or if the Unreleased sheet has a 1:1 leaked master or OG File export of it.

### Database

- You can attach your own audio file (WAV, FLAC, MP3 and so on) to any tracker entry, including rows with no link.
- Syncing reads the `Unreleased` (`gid=1241081326`) and `Released` (`gid=1617341558`) tabs and leaves out tracks without Yeat on them. `OG File` and master exports from Unreleased are moved onto the matching `Released` rows, and replaced links are updated.
- **Refresh tracker** also adds new clips, such as extra snippets for a song you already have. Otherwise the app checks every 15 minutes while it's open.
- Unless the full song replaced it, a snippet is only removed after two full syncs in a row fail to find it. Syncs started by **Refresh tracker** don't count.
- When a `Tagged` song gets an `OG File` or `Full` file, the tagged version is removed as soon as the new file is indexed. Snippets and partials the tracker drops for it go at the same time. If the new file can't be downloaded, the old ones stay.
- A local rip of a `Released` song is replaced once its `Lossless` final master leaks and has been indexed. Earlier masters never replace a rip, and neither does a file whose length is more than 15 seconds off.

### How matching works

Clips are matched by landmark fingerprints whose time offsets line up with a song. In longer clips, several windows are compared to see if they agree. If a `Released` song and its `OG` or `Demo` version both match, a tie-breaker picks between them. If the first pass finds nothing, the clip is tried again with half-hop offsets and boosted bass, and at other speeds and pitches.

The index is a set of memory-mapped NumPy files (`.uniq_hashes.npy`, `.offsets.npy` and `.track_t.npy`) stored next to the database. Lookups take under 40 ms once it is warm, and it reloads by itself when the database changes, even while the API or bot is handling requests.

## Adding your own files or syncing from scratch

Importing a ready-made snapshot is easier, so try that first. To add a file that is missing, unlinked or out of date, go to **Database → Add Your Own File to a Tracker Entry** in the web GUI, search for the song, select its row, choose your file and click **Fingerprint & Add to Database**.

From the command line:

```bash
# Sync Unreleased (default), Released, or both directly from Google Sheets
python -m yeat_fp sync
python -m yeat_fp sync --tab released
python -m yeat_fp sync --tab all

# Index clean official local album rips matched to the Released sheet
python -m yeat_fp index-local "D:\music\Yeat - Lyfë (FLAC) [24-Bit 44.1-kHz]"
```

## Command line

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

## HTTP API

To change the defaults, copy `.env.example` to `.env`:

- `YEAT_FP_API_KEY`: require an `X-API-Key` header on `/identify`, `/stats`, and `/api/*`. The web GUI asks for the key when this is set.
- `YEAT_FP_MAX_UPLOAD_MB`: upload size limit in MB for `/identify`. Leave it blank for no limit when running locally.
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

## Discord bot and Python library

1. Copy `.env.example` to `.env` and set `DISCORD_BOT_TOKEN` (`DISCORD_LOG_CHANNEL_ID` is optional).
2. Run `python -m yeat_fp bot --auto-sync-hours 12`. The bot adds `/identify`, `/timeline`, `Identify Song`, `/stats` and `/sync`.

To add it to a `discord.py` bot you already have, load the cog:

```python
from yeat_fp.bot import YeatIdentifyCog

await bot.add_cog(YeatIdentifyCog(bot, "data/fingerprints.db", auto_sync_hours=12))
```

To use it from Python:

```python
import asyncio
from yeat_fp import YeatFingerprinter

fp = YeatFingerprinter("data/fingerprints.db")
result = await asyncio.to_thread(fp.identify_bytes, await attachment.read(), suffix=".mp3")
if result.matched and result.best:
    print(result.best.name, f"{result.best.accuracy_pct}%", result.best.primary_url, result.best.sheet_url)
```

## Using it for another artist

If another artist has a similar Google Sheets tracker, you can build a database from that instead. [docs/CUSTOM_TRACKER_GUIDE.md](docs/CUSTOM_TRACKER_GUIDE.md) covers what to change.

## Troubleshooting

- **`ffmpeg` not found**: install `ffmpeg` and make sure it's on your `PATH`, then restart your terminal or launcher. Check with `python -m yeat_fp doctor`.
- **FastAPI / Uvicorn missing**: run `pip install -e ".[server]"` inside the repo folder.
- **Port already in use**: start on another port with `python -m yeat_fp serve --port 8790 --open` (or pass `--port 8790` to `Start GUI.bat` / `start-gui.sh`).
- **Large WAV or long recording is slow**: FFmpeg has to decode the whole file to mono 11,025 Hz PCM first, so big lossless files and Timeline scans take a while.
- **RAR snapshot rejected**: extract the `.db` file and import that, or use a `.db.xz` / `.zip` snapshot.

## Credits and license

The **Yeat Tracker editors** maintain the tracker data, eras, metadata and archive links ([Google Sheet](https://docs.google.com/spreadsheets/d/1FUzAZyTCgFTVxQ--qbCAS2bUk4dsAw6ASxwjURPHbyI/edit)). The code was vibecoded with AI and is released under the [MIT License](LICENSE).
