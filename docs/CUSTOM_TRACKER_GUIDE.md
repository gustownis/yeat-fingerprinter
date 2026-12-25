# Using the fingerprinter with another artist's tracker

You can fork this repo and build a database for any artist whose tracker is a public Google Sheet. The sheet can have an Unreleased tab, a Released tab or both.

## What you need to change

These parts work for any artist:

- The fingerprinting itself (`yeat_fp/fingerprint.py`)
- The SQLite database and memory-mapped CSR v2 index (`yeat_fp/db.py`, `yeat_fp/fast_index.py`)
- Timeline mode, speed/pitch fallback, mic listening, and sibling-version consolidation (`yeat_fp/api.py`)
- Inline URL embeds for YouTube, SoundCloud, TikTok, Instagram, Streamable, and direct media (`yeat_fp/embeds.py`)
- `.db.xz` / `.zip` / `.db` snapshot import & export, web GUI, CLI, HTTP API, and Discord bot

These need changing for your artist or tracker:

- Google Sheet ID and tab GIDs (`yeat_fp/config.py` / `.env`)
- The filter that keeps only songs with your artist on them, and the Yeat-only overrides (`yeat_fp/sheet.py`, `yeat_fp/db.py`, `yeat_fp/metadata.py`)
- Column headers, if your sheet names them differently (`yeat_fp/sheet.py`)
- Audio hosts, if your tracker uses any besides `pillows.su` / `imgur.gg`
- Era covers, accent color, and the name and links in the interface

## Prerequisites

- **Python 3.10+**
- **`ffmpeg`** on `PATH`
- Optional: **`yt-dlp`** on `PATH` (for SoundCloud/YouTube links) and **`mutagen`** (for local album tagging via `index-local`)
- Install with `pip install -e ".[all]"` (or `pip install -e ".[server]"` if you skip bulk local tagging)
- A Google Sheet set to **Anyone with the link can view** so CSV/XLSX export URLs (`/export?format=csv&gid=...` and `/export?format=xlsx&gid=...`) work without OAuth

## Step 1: Point it at your Google Sheet

Open your tracker in Google Sheets and copy the IDs from the URL:

```text
https://docs.google.com/spreadsheets/d/<SHEET_ID>/edit?gid=<TAB_GID>#gid=<TAB_GID>
```

Update the defaults in `yeat_fp/config.py`:

```python
DEFAULT_SHEET_ID = "your_google_sheet_id"
DEFAULT_SHEET_GID = "your_unreleased_tab_gid"
RELEASED_SHEET_GID = "your_released_tab_gid"
ALLOWED_AVAILABLE_LENGTH = frozenset(
    {"Full", "OG File", "Edited", "Partial", "Snippet", "Tagged", "Conflicting Sources"}
)
```

`ALLOWED_AVAILABLE_LENGTH` has to match the values in your tracker's `Available Length` column exactly, including upper and lower case.

To try it without editing `config.py`, copy `.env.example` to `.env`:

```env
YEAT_FP_DB=data/fingerprints.db
YEAT_FP_SHEET_ID=your_google_sheet_id
YEAT_FP_SHEET_GID=your_unreleased_tab_gid
YEAT_FP_AUTO_UPDATE=0
```

`YEAT_FP_AUTO_UPDATE=0` stops the launchers from pulling from `gustownis/yeat-fingerprinter` while you work on your fork.

## Step 2: Change the artist filter and clear the Yeat overrides

### `yeat_fp/sheet.py`
1. Update the vocal/artist regexes near the top of the file:
   - `_YEAT_WORD_RE`: match your artist's name and common aliases (e.g. `r"\b(?:carti|playboi carti)\b"`)
   - `_YEAT_FEAT_RE`: match `(feat./ft./with <Artist>)`
   - `has_yeat_vocals()`: rows without `" - "` in line 1 are assumed solo tracks by the tracker's main artist; rows formatted as `OtherArtist - Title` are kept only if your artist matches as main artist or `(feat./ft./with ...)`
   - `_extract_prod_tokens()` and `_collaborator_tokens()`: replace `"yeat"` / `"lil yeat"` with your artist's name/aliases so your artist isn't counted as a collaborator
2. Empty the export allowlist, which only holds a Yeat exception:
   ```python
   PROMOTED_EXPORT_SOURCE_KEYS: frozenset[str] = frozenset()
   ```
   (Right now this holds `imgur:gVkEGaC`, a Yeat-only override for `The Bell [V5]`.)

### `yeat_fp/db.py`
Empty this migration, which cleans up one Yeat duplicate:

```python
_PROMOTED_PAIR_MIGRATIONS: tuple[tuple[str, str], ...] = ()
```

(Right now this migrates Yeat's `The Bell` local rip onto `imgur:gVkEGaC`.)

### `yeat_fp/metadata.py`
- Update the default `artist = "Yeat"` fallback in `parse_name_cell()` (both the empty-source return dict and the default assignment before splitting `"Artist - Title"`).
- Check `_detect_tier_badge()` if your tracker uses different leading emojis for grails / best-of / special tracks (currently `🏆` → `Grail`, `⭐` → `Best Of`, `✨` → `Special`).

## Step 3: Match the column headers

The CSV parser looks through the first 25 rows of each tab for headers that start with the text below. It ignores case and only reads the first line of the cell.

### Unreleased tab (`_locate_columns()` in `yeat_fp/sheet.py`)

| Header prefix | Internal key | Required |
|---|---|---|
| `era` | `era` | Recommended |
| `name` | `name` | Yes |
| `notes` | `notes` | Recommended |
| `track length` | `track_length` | Optional |
| `file date` | `file_date` | Optional |
| `first preview` | `first_preview` | Optional |
| `leak date` | `leak_date` | Optional |
| `og file leak date` | `og_file_leak_date` | Optional |
| `type` | `track_type` | Optional |
| `available length` | `available_length` | Yes |
| `quality` | `quality` | Optional |
| `link(s)` | `links` | Yes |

### Released tab (`_locate_released_columns()` in `yeat_fp/sheet.py`)

| Header prefix | Internal key | Required |
|---|---|---|
| `rec. era` | `rec_era` | Optional |
| `rel. era` | `rel_era` | Recommended |
| `name` | `name` | Yes |
| `notes` | `notes` | Optional |
| `track length` | `track_length` | Optional |
| `date` | `date` | Optional |
| `type` | `track_type` | Yes |
| `streaming` | `streaming` | Optional |
| `link(s)` | `links` | Yes |

If your Released tab has only one `Era` column instead of `Rec. Era` and `Rel. Era`, add `"era": "rel_era"` to `expected` inside `_locate_released_columns()`.

If your tracker only has an Unreleased tab, you can skip the Released settings and run `sync --tab unreleased`.

### Cell notes and row links
- `parse_xlsx_cell_notes()` in `yeat_fp/sheet.py` reads Excel comments from column `K` (audio properties) and column `E` (file timestamps). If those columns sit at different letters on your Unreleased tab, update the `"K"` / `"E"` keys (or disable the XLSX fetch in `sync.py` if your sheet has no cell notes).
- `build_sheet_row_url()` in `yeat_fp/db.py` jumps to column `C` on Released and column `B` on Unreleased. Update those letters if your `Name` column is elsewhere.

### Test the parser before downloading any audio

This prints the row counts and a sample entry, so you can see whether the columns and filter are right:

```bash
python -c "import asyncio; from yeat_fp.sheet import fetch_unreleased_tracks; r = asyncio.run(fetch_unreleased_tracks()); print('entries:', len(r.entries), 'exports:', len(r.released_exports), 'excluded:', len(r.excluded_non_yeat), 'no_link:', len(r.skipped_no_link)); print('sample:', r.entries[0] if r.entries else None)"
```

## Step 4: Add other audio hosts

The downloader already supports:
- **`pillows.su` / `pillowcase.su`** (direct API + preview/download proxy)
- **`imgur.gg`** (direct CDN resolution + preview/download proxy)
- **SoundCloud & YouTube** via `yt-dlp` fallback (`_pick_ytdlp_urls()` in `yeat_fp/sheet.py`)

If your tracker hosts files somewhere else (for example Pixeldrain, Krakenfiles, or Catbox), add the host in four places:

1. `yeat_fp/sheet.py`: add a URL regex, build a stable `source_key` (e.g. `catbox:<id>`), and emit it in `parse_unreleased_csv()` / `parse_released_csv()`.
2. `yeat_fp/downloader.py`: add download handling inside `download_track_audio()`. Keep using `validate_public_http_url()` and `MAX_INDEX_DOWNLOAD_BYTES` there.
3. `yeat_fp/metadata.py`: recognize the host in `extract_direct_download_urls()` and `categorize_urls()` so the web GUI shows preview and download buttons.
4. `yeat_fp/server.py`: add the host in `_build_proxy_candidates()` / `_open_proxy_stream()` so `/api/tracks/<id>/download` and `/api/tracks/<id>/preview` can stream it.

## Step 5: Change the covers, colors and branding

- **Era cover art (`yeat_fp/web/era_covers.json`)**: map each era name from your sheet to an image URL. Matching checks exact name, accent-stripped lowercase, and base era (stripping `[V1]` / `(Deluxe)` suffixes):
  ```json
  {
    "Era One": "https://example.com/era-one.jpg",
    "Era Two [V1]": "https://example.com/era-two.jpg"
  }
  ```
- **web GUI text & links (`yeat_fp/web/index.html`)**: update `<title>`, header `<h1>`, footer label, first-visit disclaimer modal, tracker spreadsheet URL, and Discord invite link.
- **Colors & icon (`yeat_fp/web/assets/styles.css`, `yeat_fp/web/assets/favicon.svg`)**: change the accent CSS variables under `:root` (`--purple`, `--purple-hover`, `--purple-active`, `--accent`, `--accent-soft`) and swap `favicon.svg`.
- **Auto-updater (`yeat_fp/updater.py`)**: point `REPO_URL` at your own GitHub fork so users pull updates from you instead of `gustownis/yeat-fingerprinter`.
- **Command line and bot text (optional)**: update the wording in `yeat_fp/cli.py` and `yeat_fp/bot.py`.

## Step 6: Build, test and share your database

Start with an empty `data/` folder and run:

```bash
# 1. Verify Python, ffmpeg, and optional yt-dlp
python -m yeat_fp doctor

# 2. Index tracks from your Google Sheet
python -m yeat_fp sync --tab unreleased
# Or index both Unreleased and Released (plus export promotion):
python -m yeat_fp sync --tab all

# 3. Optional: add clean local lossless album rips for Released rows
python -m yeat_fp index-local "path/to/Artist - Album (FLAC)"

# 4. Inspect or retry failed links
python -m yeat_fp failed
python -m yeat_fp sync --retry-failed

# 5. Deduplicate Released rows, VACUUM SQLite, and build CSR v2 mmap sidecars
python -m yeat_fp optimize

# 6. Export a shareable snapshot (smallest LZMA2 archive, or use .zip)
python -m yeat_fp export-db artist_snapshot.db.xz
```

Then start the GUI and try a few snippets:

```bash
python -m yeat_fp serve --open
```

When you share it:
- Keep `data/` and `*.db.xz` out of git (they are already in `.gitignore`).
- Share `artist_snapshot.db.xz` on Discord, a file host or GitHub releases. Users can drop it into the **Database** tab (or run `python -m yeat_fp import-db artist_snapshot.db.xz`).
- If a track has no link on the sheet, users can attach their own file in **Database → Add Your Own File to a Tracker Entry**.

## Good to know

- **Don't change the DSP constants once you have a database**: `SAMPLE_RATE`, `N_FFT`, `HOP_LENGTH`, `FREQ_BANDS`, `PEAK_*`, `DT_*`, `FAN_OUT`, and `MAX_DF` in `yeat_fp/config.py` define the hash format. If you change any of them, bump `DSP_VERSION` and rebuild the database from scratch.
- **Open the GUI on `http://localhost:8787`** (not `http://127.0.0.1:8787`). YouTube blocks embeds when the page address is a raw IP.
- **Large databases**: 1,800 tracks take up roughly 500 MB in SQLite plus 160 MB for the index, or about 105 MB as a `.db.xz`. Run `optimize` before `export-db` to keep the file small and lookups fast.
- **Unit tests**: run `python -m unittest discover -s tests` after your edits. Several tests in `tests/test_sheet.py` and `tests/test_fingerprint.py` assert Yeat-specific names, regexes, and `imgur:gVkEGaC` fixtures, so update those to match your tracker rules if you change them.
