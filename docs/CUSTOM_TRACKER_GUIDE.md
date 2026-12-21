# Adapting This Fingerprinter to Another Artist's Tracker

This guide covers how to fork the repo and build a fingerprint database for any other artist whose tracker lives in a public Google Sheet (Unreleased tab, Released tab, or both).

## What Works Out of the Box vs. What You Change

**Keep as-is:**
- Shazam-style constellation fingerprinting (`yeat_fp/fingerprint.py`)
- SQLite storage + CSR v2 memory-mapped fast index (`yeat_fp/db.py`, `yeat_fp/fast_index.py`)
- Timeline mode, speed/pitch fallback, mic listening, and sibling-version consolidation (`yeat_fp/api.py`)
- Inline URL embeds for YouTube, SoundCloud, TikTok, Instagram, Streamable, and direct media (`yeat_fp/embeds.py`)
- `.db.xz` / `.zip` / `.db` snapshot import & export, Web GUI, CLI, HTTP API, and Discord bot

**Swap for your artist/tracker:**
- Google Sheet ID and tab GIDs (`yeat_fp/config.py` / `.env`)
- Artist vocal filter and Yeat-only overrides (`yeat_fp/sheet.py`, `yeat_fp/db.py`, `yeat_fp/metadata.py`)
- Column header mappings if your sheet uses different column names (`yeat_fp/sheet.py`)
- Audio host extractors if your tracker uses hosts other than `pillows.su` / `imgur.gg`
- Era cover art, accent color, and UI/repo branding

## Prerequisites

- **Python 3.10+**
- **`ffmpeg`** on `PATH`
- Optional: **`yt-dlp`** on `PATH` (for SoundCloud/YouTube links) and **`mutagen`** (for local album tagging via `index-local`)
- Install with `pip install -e ".[all]"` (or `pip install -e ".[server]"` if you skip bulk local tagging)
- A Google Sheet set to **Anyone with the link can view** so CSV/XLSX export URLs (`/export?format=csv&gid=...` and `/export?format=xlsx&gid=...`) work without OAuth

---

## Step 1: Point to Your Google Sheet

Open your tracker in Google Sheets and grab the IDs from the URL:

```text
https://docs.google.com/spreadsheets/d/<SHEET_ID>/edit?gid=<TAB_GID>#gid=<TAB_GID>
```

Update the defaults in `yeat_fp/config.py`:

```python
DEFAULT_SHEET_ID = "your_google_sheet_id"
DEFAULT_SHEET_GID = "your_unreleased_tab_gid"
RELEASED_SHEET_GID = "your_released_tab_gid"
ALLOWED_AVAILABLE_LENGTH = frozenset(
    {"Full", "OG File", "Edited", "Partial", "Snippet", "Tagged"}
)
```

Adjust `ALLOWED_AVAILABLE_LENGTH` to match the exact values used in your tracker's `Available Length` column (case-sensitive).

If you want to test without editing `config.py` yet, copy `.env.example` to `.env`:

```env
YEAT_FP_DB=data/fingerprints.db
YEAT_FP_SHEET_ID=your_google_sheet_id
YEAT_FP_SHEET_GID=your_unreleased_tab_gid
YEAT_FP_AUTO_UPDATE=0
```

Setting `YEAT_FP_AUTO_UPDATE=0` prevents launchers from trying to pull from `gustownis/yeat-fingerprinter` while you work on your fork.

---

## Step 2: Swap Artist Filtering and Clear Yeat-Specific Overrides

### `yeat_fp/sheet.py`
1. Update the vocal/artist regexes near the top of the file:
   - `_YEAT_WORD_RE` — match your artist's name and common aliases (e.g. `r"\b(?:carti|playboi carti)\b"`)
   - `_YEAT_FEAT_RE` — match `(feat./ft./with <Artist>)`
   - `has_yeat_vocals()` — rows without `" - "` in line 1 are assumed solo tracks by the tracker's main artist; rows formatted as `OtherArtist - Title` are kept only if your artist matches as main artist or `(feat./ft./with ...)`
   - `_extract_prod_tokens()` and `_collaborator_tokens()` — replace `"yeat"` / `"lil yeat"` with your artist's name/aliases so collaborator cross-matching stays clean
2. Clear the Yeat-specific one-off export allowlist:
   ```python
   PROMOTED_EXPORT_SOURCE_KEYS: frozenset[str] = frozenset()
   ```
   (Right now this holds `imgur:gVkEGaC`, a Yeat-only override for `The Bell [V5]`.)

### `yeat_fp/db.py`
Clear the Yeat-specific duplicate cleanup migration:

```python
_PROMOTED_PAIR_MIGRATIONS: tuple[tuple[str, str], ...] = ()
```

(Right now this migrates Yeat's `The Bell` local rip onto `imgur:gVkEGaC`.)

### `yeat_fp/metadata.py`
- Update the default `artist = "Yeat"` fallback in `parse_name_cell()` (both the empty-source return dict and the default assignment before splitting `"Artist - Title"`).
- Check `_detect_tier_badge()` if your tracker uses different leading emojis for grails / best-of / special tracks (currently `🏆` → `Grail`, `⭐` → `Best Of`, `✨` → `Special`).

---

## Step 3: Align Column Headers (and Optional Cell Notes)

The CSV parser searches the first 25 rows of each tab for matching header prefixes (case-insensitive, first line of the cell).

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

If your tracker only has an Unreleased tab, you do not need to configure Released at all — just run `sync --tab unreleased`.

### Cell notes & row jump links
- `parse_xlsx_cell_notes()` in `yeat_fp/sheet.py` reads Excel comments from column `K` (audio properties) and column `E` (file timestamps). If those columns sit at different letters on your Unreleased tab, update the `"K"` / `"E"` keys (or disable the XLSX fetch in `sync.py` if your sheet has no cell notes).
- `build_sheet_row_url()` in `yeat_fp/db.py` jumps to column `C` on Released and column `B` on Unreleased. Update those letters if your `Name` column is elsewhere.

### Dry-run the CSV parser before downloading any audio
Run a quick check to confirm columns, row counts, and filtering look right:

```bash
python -c "import asyncio; from yeat_fp.sheet import fetch_unreleased_tracks; r = asyncio.run(fetch_unreleased_tracks()); print('entries:', len(r.entries), 'exports:', len(r.released_exports), 'excluded:', len(r.excluded_non_yeat), 'no_link:', len(r.skipped_no_link)); print('sample:', r.entries[0] if r.entries else None)"
```

---

## Step 4: Audio Hosts (If Not `pillows.su` / `imgur.gg`)

Out of the box, the downloader supports:
- **`pillows.su` / `pillowcase.su`** (direct API + preview/download proxy)
- **`imgur.gg`** (direct CDN resolution + preview/download proxy)
- **SoundCloud & YouTube** via `yt-dlp` fallback (`_pick_ytdlp_urls()` in `yeat_fp/sheet.py`)

If your tracker hosts files somewhere else (for example Pixeldrain, Krakenfiles, or Catbox), wire it up in four places:

1. **`yeat_fp/sheet.py`** — add a URL regex, build a stable `source_key` (e.g. `catbox:<id>`), and emit it in `parse_unreleased_csv()` / `parse_released_csv()`.
2. **`yeat_fp/downloader.py`** — add download handling inside `download_track_audio()` (respecting `validate_public_http_url()` and `MAX_INDEX_DOWNLOAD_BYTES`).
3. **`yeat_fp/metadata.py`** — recognize the host in `extract_direct_download_urls()` and `categorize_urls()` so the Web GUI shows preview and download buttons.
4. **`yeat_fp/server.py`** — add the host in `_build_proxy_candidates()` / `_open_proxy_stream()` so `/api/tracks/<id>/download` and `/api/tracks/<id>/preview` can stream it cleanly.

---

## Step 5: Era Covers, Theme Colors, and Branding

- **Era cover art (`yeat_fp/web/era_covers.json`)**: map each era name from your sheet to an image URL. Matching checks exact name, accent-stripped lowercase, and base era (stripping `[V1]` / `(Deluxe)` suffixes):
  ```json
  {
    "Era One": "https://example.com/era-one.jpg",
    "Era Two [V1]": "https://example.com/era-two.jpg"
  }
  ```
- **Web GUI text & links (`yeat_fp/web/index.html`)**: update `<title>`, header `<h1>`, footer label, first-visit disclaimer modal, tracker spreadsheet URL, and Discord invite link.
- **Colors & icon (`yeat_fp/web/assets/styles.css`, `yeat_fp/web/assets/favicon.svg`)**: tweak the accent CSS variables under `:root` (`--purple`, `--purple-hover`, `--purple-active`, `--accent`, `--accent-soft`) and swap `favicon.svg`.
- **Auto-updater (`yeat_fp/updater.py`)**: point `REPO_URL` at your own GitHub fork so users pull updates from you instead of `gustownis/yeat-fingerprinter`.
- **Optional**: update user-facing text strings in `yeat_fp/cli.py` and `yeat_fp/bot.py`.

---

## Step 6: Build, Optimize, Test, and Share Your Database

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

Start the GUI and test a few snippets:

```bash
python -m yeat_fp serve --open
```

When sharing your project:
- Keep `data/` and `*.db.xz` out of git (they are already in `.gitignore`).
- Share `artist_snapshot.db.xz` via Discord, a file host, or releases so users can drop it straight into the **Database** tab (or run `python -m yeat_fp import-db artist_snapshot.db.xz`).
- For tracks missing links on the sheet, users can also attach their own local files in **Database → Add Your Own File to a Tracker Entry**.

---

## Good to Know

- **Do not change DSP constants mid-database**: `SAMPLE_RATE`, `N_FFT`, `HOP_LENGTH`, `FREQ_BANDS`, `PEAK_*`, `DT_*`, `FAN_OUT`, and `MAX_DF` in `yeat_fp/config.py` define the hash format. If you change any of them, bump `DSP_VERSION` and rebuild the database from scratch.
- **Open the GUI on `http://localhost:8787`** (not `http://127.0.0.1:8787`). YouTube blocks inline iframe embeds when the referrer is a raw IP address.
- **Large databases**: 1,800 tracks is roughly 500 MB SQLite + 160 MB CSR v2 index (~105 MB compressed as `.db.xz`). Running `optimize` before `export-db` keeps the file size down and lookups fast.
- **Unit tests**: run `python -m unittest discover -s tests` after your edits. Note that several tests in `tests/test_sheet.py` and `tests/test_fingerprint.py` assert Yeat-specific names, regexes, and `imgur:gVkEGaC` fixtures, so update those to match your tracker rules if you change them.
