"""Offline sync_sheet harness: a fake sheet and fake downloads against a temp database."""

from __future__ import annotations

import asyncio
import csv
import io
import zlib
from unittest import mock

import yeat_fp.sheet as sheet_mod
import yeat_fp.sync as sync_mod
from yeat_fp.config import RELEASED_SHEET_GID
from yeat_fp.db import FingerprintDB
from yeat_fp.sheet import TrackEntry, released_song_key

UNRELEASED_HEADER = [
    "Era", "Name", "Notes", "Track Length", "File Date", "First Preview", "Leak Date",
    "OG File Leak Date", "Type", "Available Length", "Quality", "Link(s)",
]
RELEASED_HEADER = [
    "Rec. Era", "Rel. Era", "Name", "Notes", "Track Length", "Date", "Type", "Streaming", "Link(s)",
]


def link(n: int) -> str:
    return f"https://pillows.su/f/{n:032x}"


def unreleased(name, url, avail="Full", typ="Throwaway", notes="n"):
    return ["ADL", name, notes, "2:30", "", "", "", "", typ, avail, "CD Quality", url]


def released(name, url, typ="Album Track"):
    return ["ADL", "ADL", name, "n", "2:30", "2025", typ, "Yes", url]


def released_entry(name, key, row, typ="Album Track", urls=()):
    return TrackEntry(
        source_key=key, sheet_row=row, era="ADL", name=name, full_name_cell=name, notes="n",
        track_length="2:30", file_date="", first_preview="", leak_date="", og_file_leak_date="",
        track_type=typ, available_length="Released", quality="Yes", primary_url="",
        sheet_tab="Released", sheet_gid=RELEASED_SHEET_GID,
        group_key=released_song_key("ADL", name, typ), all_urls=list(urls),
    )


def _csv(header, rows):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    writer.writerows(rows)
    return buf.getvalue()


def run_sync(db_path, unreleased_rows, released_rows, *, dead_keys=(), **kwargs):
    """Run sync_sheet; returns (summary, list of downloaded source keys).

    Downloading any of dead_keys fails.
    """
    downloads: list[str] = []

    async def fake_fetch(_sheet_id, gid, **_kw):
        if gid == RELEASED_SHEET_GID:
            return _csv(RELEASED_HEADER, released_rows)
        return _csv(UNRELEASED_HEADER, unreleased_rows)

    async def fake_process(entry, *_args):
        downloads.append(entry.source_key)
        if entry.source_key in dead_keys:
            return entry, None, 0.0, None, "HTTP 404"
        src = "ytdlp" if entry.source_key.startswith("ytdlp") else "pillows_get"
        base = zlib.crc32(entry.source_key.encode()) % 100000
        return entry, src, 150.0, [(base + i, i) for i in range(5)], None

    kwargs.setdefault("tab", "all")
    with (
        mock.patch.object(sheet_mod, "_fetch_sheet_csv", fake_fetch),
        mock.patch.object(sync_mod, "_process_one", fake_process),
        mock.patch.object(
            sync_mod, "fetch_unreleased_cell_notes", mock.AsyncMock(return_value={"K": {}, "E": {}})
        ),
    ):
        summary = asyncio.run(
            sync_mod.sync_sheet(db_path=db_path, show_progress=False, rebuild_index=False, **kwargs)
        )
    return summary, downloads


def tracks(db_path):
    with FingerprintDB(db_path) as db:
        return {
            r["name"]: dict(r)
            for r in db.conn.execute("SELECT * FROM tracks WHERE status = 'indexed'")
        }
