"""Command-line interface for yeat_fp."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from .api import YeatFingerprinter
from .config import DEFAULT_CONCURRENCY, MAX_QUERY_SECONDS, get_db_path
from .db import FingerprintDB, import_snapshot
from .sync import sync_sheet

app = typer.Typer(
    name="yeat-fp",
    help="Shazam-style audio fingerprinter for Yeat's unreleased & released tracker.",
    no_args_is_help=True,
)
console = Console()


def _fmt_mmss(seconds: float) -> str:
    secs = max(0, int(round(seconds)))
    return f"{secs // 60}:{secs % 60:02d}"


def _fmt_pct(pct: float) -> str:
    if pct >= 99.95:
        return "100%"
    return f"{pct:.1f}%"


def _fmt_modifiers(speed: float, pitch_st: float) -> str:
    parts: list[str] = []
    if abs(speed - 1.0) >= 0.01:
        direction = "sped up" if speed > 1.0 else "slowed"
        parts.append(f"~{speed:.2f}x {direction}")
    if abs(pitch_st) >= 0.5:
        sign = "+" if pitch_st > 0 else ""
        parts.append(f"~{sign}{pitch_st:.0f} st pitched")
    return (", " + ", ".join(parts)) if parts else ""


def _is_url(value: str) -> bool:
    low = value.lower()
    return low.startswith("http://") or low.startswith("https://")


@app.command()
def sync(
    db: Optional[Path] = typer.Option(
        None, "--db", help="Path to SQLite fingerprint database."
    ),
    sheet_id: Optional[str] = typer.Option(
        None, "--sheet-id", help="Google Sheets document ID."
    ),
    gid: Optional[str] = typer.Option(
        None, "--gid", help="Google Sheet tab GID."
    ),
    tab: str = typer.Option(
        "unreleased",
        "--tab",
        help="Which tracker tab(s) to sync: unreleased, released, or all.",
    ),
    categories: Optional[str] = typer.Option(
        None,
        "--categories",
        help="Comma-separated Available Length filter for Unreleased (default: Full,OG File,Edited,Partial,Snippet,Tagged).",
    ),
    include_ytdlp: bool = typer.Option(
        True,
        "--ytdlp/--no-ytdlp",
        help="Allow yt-dlp fallback for SoundCloud/YouTube-only Released tracks.",
    ),
    limit: Optional[int] = typer.Option(
        None, "--limit", min=1, help="Index at most N new tracks."
    ),
    concurrency: int = typer.Option(
        DEFAULT_CONCURRENCY, "--concurrency", min=1, max=16, help="Concurrent downloads."
    ),
    retry_failed: bool = typer.Option(
        False, "--retry-failed", help="Retry tracks that failed in earlier runs."
    ),
    force: bool = typer.Option(
        False, "--force", help="Re-download and re-fingerprint already-indexed tracks."
    ),
    raw: bool = typer.Option(
        False,
        "--raw",
        help="Prefer original files via /api/download/{id} before /api/get/{id}.",
    ),
    keep_audio: Optional[Path] = typer.Option(
        None, "--keep-audio", help="Optional directory to keep downloaded audio files."
    ),
    prune_stale: bool = typer.Option(
        True,
        "--prune/--no-prune",
        help="Automatically delete old snippet clips replaced by full leaks or removed from sheet.",
    ),
    no_index: bool = typer.Option(
        False, "--no-index", help="Skip rebuilding the fast memory-mapped NumPy index."
    ),
) -> None:
    """Fetch Yeat tracker tab(s) and incrementally build the fingerprint database."""
    parsed_cats = (
        frozenset(c.strip() for c in categories.split(",") if c.strip())
        if categories
        else None
    )
    try:
        summary = asyncio.run(
            sync_sheet(
                db_path=db,
                sheet_id=sheet_id,
                gid=gid,
                tab=tab,
                categories=parsed_cats,
                include_ytdlp=include_ytdlp,
                limit=limit,
                concurrency=concurrency,
                retry_failed=retry_failed,
                force=force,
                prefer_raw=raw,
                keep_audio_dir=keep_audio,
                prune_stale=prune_stale,
                rebuild_index=not no_index,
                console=console,
            )
        )
    except KeyboardInterrupt:
        console.print("[yellow]Sync interrupted. Progress so far has been saved.[/yellow]")
        raise typer.Exit(code=130)

    table = Table(title="Sync Summary")
    table.add_column("Metric", style="cyan")
    table.add_column("Count", justify="right", style="bold")
    table.add_row("Matching sheet rows", str(summary.total_matching_length))
    table.add_row("Excluded (non-Yeat)", str(summary.excluded_non_yeat))
    table.add_row("Skipped (no supported link)", str(summary.skipped_no_link))
    table.add_row("Already indexed (metadata refreshed)", str(summary.already_indexed))
    table.add_row("Newly indexed", str(summary.newly_indexed))
    table.add_row("Pruned stale/replaced clips", str(summary.pruned_stale))
    table.add_row("Failed (this run)", str(summary.failed))
    table.add_row("Skipped previous failures", str(summary.skipped_previous_failures))
    table.add_row("Landmarks added", f"{summary.total_landmarks_added:,}")
    console.print(table)


@app.command()
def identify(
    source: str = typer.Argument(
        ..., help="Path to local audio/video file, pillows.su/imgur.gg link, or social/media URL."
    ),
    db: Optional[Path] = typer.Option(
        None, "--db", help="Path to SQLite fingerprint database."
    ),
    top: int = typer.Option(5, "--top", min=1, max=20, help="Max candidates to show."),
    max_seconds: float = typer.Option(
        MAX_QUERY_SECONDS,
        "--max-seconds",
        min=1.0,
        help="Max seconds of query clip to analyze (ignored in --timeline mode, max 600s).",
    ),
    speed_search: bool = typer.Option(
        True,
        "--speed-search/--no-speed-search",
        help="Fallback search across sped-up/slowed speeds (0.82x-1.24x).",
    ),
    pitch_search: bool = typer.Option(
        True,
        "--pitch-search/--no-pitch-search",
        help="Fallback search across ±1..3 semitones at normal tempo.",
    ),
    timeline: bool = typer.Option(
        False,
        "--timeline",
        help="Scan a long clip/IG Live (up to 10 min) and list every song with timestamps.",
    ),
    json_out: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Identify an audio/video snippet (or timeline) against the fingerprint database."""
    resolved_db = get_db_path(db)
    if not resolved_db.exists():
        console.print(f"[red]Database not found:[/red] {resolved_db}")
        raise typer.Exit(code=1)

    with YeatFingerprinter(resolved_db) as fp:
        if timeline:
            if _is_url(source):
                tl = asyncio.run(
                    fp.identify_timeline_url(
                        source, speed_search=speed_search, pitch_search=pitch_search
                    )
                )
            else:
                p = Path(source)
                if not p.is_file():
                    console.print(f"[red]File not found:[/red] {p}")
                    raise typer.Exit(code=1)
                tl = fp.identify_timeline_file(
                    p, speed_search=speed_search, pitch_search=pitch_search
                )

            if json_out:
                typer.echo(json.dumps(tl.to_dict(), indent=2, ensure_ascii=False))
                return

            if not tl.segments:
                console.print(
                    f"[yellow]No confident matches found across {tl.duration_sec:.1f}s ({tl.elapsed_ms:.0f} ms).[/yellow]"
                )
                return

            console.print(
                f"[bold green]TIMELINE:[/bold green] {len(tl.segments)} song(s) found across "
                f"{_fmt_mmss(tl.duration_sec)} ({tl.elapsed_ms:.0f} ms)"
            )
            table = Table(show_header=True)
            table.add_column("Window")
            table.add_column("Track")
            table.add_column("Era")
            table.add_column("Match", justify="right")
            table.add_column("Tab / Row")
            table.add_column("Sheet Link")
            for seg in tl.segments:
                m = seg.match
                mods = _fmt_modifiers(seg.speed_factor, seg.pitch_semitones)
                table.add_row(
                    f"{_fmt_mmss(seg.start_sec)} – {_fmt_mmss(seg.end_sec)}",
                    f"{m.name}{mods}",
                    m.era or "-",
                    _fmt_pct(m.accuracy_pct),
                    f"{m.sheet_tab} #{m.sheet_row}",
                    m.sheet_url or m.primary_url,
                )
            console.print(table)
            return

        if _is_url(source):
            resp = asyncio.run(
                fp.identify_url(
                    source,
                    top_k=top,
                    max_seconds=max_seconds,
                    speed_search=speed_search,
                    pitch_search=pitch_search,
                )
            )
        else:
            p = Path(source)
            if not p.is_file():
                console.print(f"[red]File not found:[/red] {p}")
                raise typer.Exit(code=1)
            resp = fp.identify_file(
                p,
                top_k=top,
                max_seconds=max_seconds,
                speed_search=speed_search,
                pitch_search=pitch_search,
            )

    _print_identify_response(resp, json_out=json_out)


def _print_identify_response(resp: object, *, json_out: bool) -> None:
    if json_out:
        typer.echo(json.dumps(resp.to_dict(), indent=2, ensure_ascii=False))  # type: ignore[attr-defined]
        return

    if not resp.candidates:  # type: ignore[attr-defined]
        console.print("[yellow]No fingerprint matches found.[/yellow]")
        return

    best = resp.best  # type: ignore[attr-defined]
    if resp.matched and best is not None:  # type: ignore[attr-defined]
        mod_note = _fmt_modifiers(resp.speed_factor, resp.pitch_semitones)  # type: ignore[attr-defined]
        clip_note = (
            f", clip {best.link_index}/{best.link_count}"
            if best.link_count > 1
            else ""
        )
        tab_badge = f" [{best.sheet_tab or 'Unreleased'}]"
        console.print(
            f"[bold green]MATCH:[/bold green] {best.name} "
            f"([cyan]{best.era or 'Unknown Era'}[/cyan]){tab_badge} "
            f"@ [bold]{_fmt_mmss(best.match_time_sec)}[/bold] "
            f"([bold]{_fmt_pct(best.accuracy_pct)}[/bold] match, "
            f"{best.confidence} confidence{mod_note}{clip_note}, {resp.elapsed_ms:.1f} ms)"  # type: ignore[attr-defined]
        )
        if best.primary_url:
            console.print(f"  Audio: {best.primary_url}", soft_wrap=True)
        if best.sheet_url:
            console.print(
                f"  Sheet ({best.sheet_tab or 'Unreleased'}): {best.sheet_url}",
                soft_wrap=True,
            )
    else:
        console.print(
            f"[yellow]No confident match[/yellow] (query {resp.query_duration_sec:.1f}s, "  # type: ignore[attr-defined]
            f"{resp.elapsed_ms:.1f} ms). Top candidates:"  # type: ignore[attr-defined]
        )

    table = Table(show_header=True)
    table.add_column("#", justify="right")
    table.add_column("Track")
    table.add_column("Era")
    table.add_column("Sheet")
    table.add_column("Offset", justify="right")
    table.add_column("Match", justify="right")
    table.add_column("Type / Quality")
    table.add_column("Row", justify="right")
    table.add_column("Link")
    for idx, c in enumerate(resp.candidates, start=1):  # type: ignore[attr-defined]
        avail_label = (
            f"{c.available_length} ({c.link_index}/{c.link_count})"
            if c.link_count > 1
            else c.available_length
        )
        table.add_row(
            str(idx),
            c.name,
            c.era or "-",
            c.sheet_tab or "Unreleased",
            _fmt_mmss(c.match_time_sec),
            _fmt_pct(c.accuracy_pct),
            f"{avail_label} · {c.quality}",
            f"#{c.sheet_row}" if c.sheet_row else "-",
            c.primary_url,
        )
    console.print(table)


@app.command()
def stats(
    db: Optional[Path] = typer.Option(
        None, "--db", help="Path to SQLite fingerprint database."
    ),
    json_out: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Show indexed track counts, landmark count, fast index status, and DB size."""
    resolved_db = get_db_path(db)
    if not resolved_db.exists():
        console.print(f"[red]Database not found:[/red] {resolved_db}")
        raise typer.Exit(code=1)

    with FingerprintDB(resolved_db) as fp_db:
        data = fp_db.stats()

    if json_out:
        typer.echo(json.dumps(data, indent=2, ensure_ascii=False))
        return

    table = Table(title=f"Database Stats ({data['db_path']})")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right", style="bold")
    table.add_row("DB Size", f"{data['db_size_mb']} MB")
    idx_label = (
        f"Ready (CSR v{data.get('fast_index_version') or 2}, {data.get('fast_index_size_mb', 0.0)} MB)"
        if data["fast_index_ready"]
        else "Not built"
    )
    table.add_row("Fast Mmap Index", idx_label)
    table.add_row("Unique Songs", str(data.get("unique_songs", data["indexed_tracks"])))
    table.add_row("Indexed Audio Clips", str(data["indexed_tracks"]))
    table.add_row("Failed Tracks", str(data["failed_tracks"]))
    table.add_row("Total Landmarks", f"{data['total_fingerprints']:,}")
    table.add_row("Last Sync", data["sync_meta"].get("last_sync_at", "Never"))
    for k, v in sorted(data.get("by_sheet_tab", {}).items()):
        table.add_row(f"Tab: {k}", str(v))
    for k, v in sorted(data["by_available_length"].items()):
        table.add_row(f"Available Length: {k}", str(v))
    for k, v in sorted(data["by_quality"].items()):
        table.add_row(f"Quality: {k}", str(v))
    for k, v in sorted(data["by_download_source"].items()):
        table.add_row(f"Source: {k}", str(v))
    console.print(table)


@app.command("build-index")
def build_index(
    db: Optional[Path] = typer.Option(
        None, "--db", help="Path to SQLite fingerprint database."
    ),
) -> None:
    """Build or rebuild the memory-mapped NumPy fast index from SQLite."""
    resolved_db = get_db_path(db)
    if not resolved_db.exists():
        console.print(f"[red]Database not found:[/red] {resolved_db}")
        raise typer.Exit(code=1)

    with console.status("Building memory-mapped NumPy index..."):
        with FingerprintDB(resolved_db) as fp_db:
            meta = fp_db.build_fast_index()
    console.print(
        f"[green]Built fast mmap index:[/green] {meta['rows_written']:,} landmarks "
        f"({meta['size_mb']} MB)"
    )


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", "--host", help="Bind host."),
    port: int = typer.Option(8787, "--port", min=1, max=65535, help="Bind port."),
    db: Optional[Path] = typer.Option(
        None, "--db", help="Path to SQLite fingerprint database."
    ),
    api_key: Optional[str] = typer.Option(
        None, "--api-key", help="Optional X-API-Key header required on /identify & /stats."
    ),
) -> None:
    """Start the FastAPI HTTP server for discord.js or external integrations."""
    import uvicorn

    from .server import create_app

    fastapi_app = create_app(db_path=db, api_key=api_key)
    uvicorn.run(fastapi_app, host=host, port=port)


@app.command("export-db")
def export_db(
    out: Path = typer.Argument(..., help="Output path (.db.xz compressed or .db)."),
    db: Optional[Path] = typer.Option(
        None, "--db", help="Source SQLite fingerprint database."
    ),
) -> None:
    """Export a clean compressed snapshot (.db.xz) to share with another bot host."""
    resolved_db = get_db_path(db)
    if not resolved_db.exists():
        console.print(f"[red]Database not found:[/red] {resolved_db}")
        raise typer.Exit(code=1)
    with console.status(f"Exporting snapshot to {out}..."):
        with FingerprintDB(resolved_db) as fp_db:
            info = fp_db.export_snapshot(out)
    console.print(f"[green]Exported snapshot:[/green] {info['out_path']} ({info['size_mb']} MB)")


@app.command("import-db")
def import_db(
    source: str = typer.Argument(..., help="Local .db/.db.xz file or HTTP(S) URL."),
    db: Optional[Path] = typer.Option(
        None, "--db", help="Destination SQLite fingerprint database."
    ),
) -> None:
    """Import a pre-built snapshot (.db or .db.xz) and build its fast mmap index."""
    resolved_db = get_db_path(db)
    with console.status(f"Importing snapshot into {resolved_db}..."):
        info = import_snapshot(source, resolved_db)
    console.print(
        f"[green]Imported DB:[/green] {info['unique_songs']} songs, "
        f"{info['indexed_tracks']} clips, {info['total_fingerprints']:,} landmarks "
        f"(DB {info['db_size_mb']} MB + mmap {info['fast_index_size_mb']} MB)"
    )


@app.command()
def bot(
    db: Optional[Path] = typer.Option(
        None, "--db", help="Path to SQLite fingerprint database."
    ),
    guild_id: Optional[int] = typer.Option(
        None, "--guild-id", help="Optional Discord guild ID for instant command sync."
    ),
    auto_sync_hours: Optional[float] = typer.Option(
        None,
        "--auto-sync-hours",
        min=0.5,
        help="Optional interval in hours to automatically sync new leaks from the sheet.",
    ),
    notify_channel_id: Optional[int] = typer.Option(
        None,
        "--notify-channel-id",
        help="Optional Discord channel ID to post new leak / CDQ upgrade alerts.",
    ),
) -> None:
    """Start the Discord bot (/identify, /timeline, Identify Song, /stats, /sync)."""
    from .bot import run_bot

    run_bot(
        db_path=db,
        guild_id=guild_id,
        auto_sync_hours=auto_sync_hours,
        notify_channel_id=notify_channel_id,
    )


@app.command()
def listen(
    seconds: float = typer.Option(
        8.0, "--seconds", min=2.0, max=30.0, help="Capture window length in seconds."
    ),
    device: Optional[str] = typer.Option(
        None, "--device", help="Exact audio capture device name (see --list-devices)."
    ),
    mic: bool = typer.Option(
        False, "--mic", help="Prefer microphone input instead of desktop loopback."
    ),
    list_devices_flag: bool = typer.Option(
        False, "--list-devices", help="List available FFmpeg audio capture devices and exit."
    ),
    loop: bool = typer.Option(
        False, "--loop", help="Keep listening continuously until a confident match or Ctrl+C."
    ),
    db: Optional[Path] = typer.Option(
        None, "--db", help="Path to SQLite fingerprint database."
    ),
    top: int = typer.Option(5, "--top", min=1, max=20, help="Max candidates to show."),
    speed_search: bool = typer.Option(
        True, "--speed-search/--no-speed-search", help="Sped-up / slowed fallback."
    ),
    pitch_search: bool = typer.Option(
        True, "--pitch-search/--no-pitch-search", help="Semitone shift fallback."
    ),
    json_out: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Listen to live desktop audio or microphone ('Shazam mode') and identify it."""
    from .listen import list_audio_devices, pick_default_device, record_audio_pcm

    if list_devices_flag:
        devices = list_audio_devices()
        if not devices:
            console.print("[yellow]No FFmpeg audio capture devices found.[/yellow]")
            raise typer.Exit(code=1)
        default_dev = pick_default_device(devices, prefer_loopback=not mic)
        tbl = Table(title="Audio Capture Devices")
        tbl.add_column("Default", justify="center")
        tbl.add_column("Device")
        tbl.add_column("Type")
        tbl.add_column("Backend")
        for d in devices:
            mark = "yes" if default_dev is d else ""
            tbl.add_row(
                mark,
                d.name,
                "Loopback (desktop)" if d.is_loopback else "Microphone",
                d.backend,
            )
        console.print(tbl)
        return

    resolved_db = get_db_path(db)
    if not resolved_db.exists():
        console.print(f"[red]Database not found:[/red] {resolved_db}")
        raise typer.Exit(code=1)

    with YeatFingerprinter(resolved_db) as fp:
        attempt = 0
        while True:
            attempt += 1
            try:
                if not json_out:
                    with console.status(f"Listening for {seconds:.0f}s..."):
                        pcm, dur, dev_label = record_audio_pcm(
                            device, seconds=seconds, prefer_loopback=not mic
                        )
                    if attempt == 1:
                        console.print(f"[dim]Captured {dur:.1f}s from {dev_label}[/dim]")
                else:
                    pcm, dur, _ = record_audio_pcm(
                        device, seconds=seconds, prefer_loopback=not mic
                    )
            except RuntimeError as exc:
                console.print(f"[red]{exc}[/red]")
                raise typer.Exit(code=1)

            resp = fp.identify_pcm(
                pcm,
                dur,
                top_k=top,
                speed_search=speed_search,
                pitch_search=pitch_search,
            )
            if not loop or resp.matched:
                _print_identify_response(resp, json_out=json_out)
                break
            if not json_out:
                console.print(
                    f"[yellow]Pass {attempt}: no confident match ({resp.elapsed_ms:.0f} ms). Listening again...[/yellow]"
                )


@app.command("index-local")
def index_local(
    dirs: list[Path] = typer.Argument(
        ..., help="One or more local album/track folders to index."
    ),
    db: Optional[Path] = typer.Option(
        None, "--db", help="Path to SQLite fingerprint database."
    ),
    sheet_id: Optional[str] = typer.Option(
        None, "--sheet-id", help="Google Sheets document ID."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview sheet matching and filtering without indexing."
    ),
    recursive: bool = typer.Option(
        False, "--recursive", help="Recursively scan subdirectories."
    ),
    force: bool = typer.Option(
        False, "--force", help="Re-fingerprint tracks already in DB."
    ),
    no_index: bool = typer.Option(
        False, "--no-index", help="Skip rebuilding the fast memory-mapped NumPy index."
    ),
) -> None:
    """Index clean official local rips (excluding custom masters) matched to Released sheet."""
    from .local_index import index_local_folders, print_local_summary

    summary = asyncio.run(
        index_local_folders(
            dirs,
            db_path=db,
            sheet_id=sheet_id,
            recursive=recursive,
            dry_run=dry_run,
            force=force,
            rebuild_index=not no_index,
            console=console,
        )
    )
    print_local_summary(summary, console, dry_run=dry_run)


@app.command("promote-og-files")
def promote_og_files(
    db: Optional[Path] = typer.Option(
        None, "--db", help="Path to SQLite fingerprint database."
    ),
    sheet_id: Optional[str] = typer.Option(
        None, "--sheet-id", help="Google Sheets document ID."
    ),
) -> None:
    """Move Unreleased OG File / Master / Pre-mp3cut exports onto Released rows."""
    from .config import RELEASED_SHEET_GID, get_sheet_id
    from .sheet import fetch_all_released_yeat_rows

    resolved_db = get_db_path(db)
    if not resolved_db.exists():
        console.print(f"[red]Database not found:[/red] {resolved_db}")
        raise typer.Exit(code=1)

    released_rows = asyncio.run(
        fetch_all_released_yeat_rows(
            sheet_id=get_sheet_id(sheet_id), gid=RELEASED_SHEET_GID
        )
    )
    with console.status("Promoting Unreleased OG files to Released rows..."):
        with FingerprintDB(resolved_db) as fp_db:
            res = fp_db.promote_released_og_files(released_rows)

    table = Table(title="Promote OG Files Summary")
    table.add_column("Metric", style="cyan")
    table.add_column("Count", justify="right", style="bold")
    table.add_row("Promoted to Released", str(res["promoted"]))
    table.add_row("30s previews replaced", str(res["replaced_previews"]))
    table.add_row("Duplicate OG files pruned", str(res["pruned_duplicates"]))
    table.add_row("Unmatched exports kept", str(res["unmatched_kept"]))
    console.print(table)


@app.command()
def optimize(
    db: Optional[Path] = typer.Option(
        None, "--db", help="Path to SQLite fingerprint database."
    ),
) -> None:
    """VACUUM SQLite, checkpoint WAL, and rebuild the compact CSR v2 mmap index."""
    resolved_db = get_db_path(db)
    if not resolved_db.exists():
        console.print(f"[red]Database not found:[/red] {resolved_db}")
        raise typer.Exit(code=1)

    with console.status("Optimizing SQLite DB and rebuilding CSR v2 index..."):
        with FingerprintDB(resolved_db) as fp_db:
            res = fp_db.optimize()

    table = Table(title="Optimize Summary")
    table.add_column("Metric", style="cyan")
    table.add_column("Before", justify="right")
    table.add_column("After", justify="right", style="bold green")
    table.add_row("SQLite DB", f"{res['db_size_before_mb']} MB", f"{res['db_size_after_mb']} MB")
    table.add_row(
        "Fast Mmap Index",
        f"{res['index_size_before_mb']} MB",
        f"{res['index_size_after_mb']} MB",
    )
    table.add_row("Landmarks", "-", f"{res['rows_written']:,}")
    table.add_row("Unique Hashes", "-", f"{res['unique_hashes']:,}")
    console.print(table)


@app.command("upgrade-previews")
def upgrade_previews(
    db: Optional[Path] = typer.Option(
        None, "--db", help="Path to SQLite fingerprint database."
    ),
    limit: Optional[int] = typer.Option(
        None, "--limit", min=1, help="Upgrade at most N tracks."
    ),
    concurrency: int = typer.Option(
        4, "--concurrency", min=1, max=8, help="Concurrent YouTube lookups/downloads."
    ),
    include_failed: bool = typer.Option(
        True,
        "--include-failed/--previews-only",
        help="Also rescue failed Released tracks (dead SoundCloud/404 links).",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Search and validate matches without modifying DB."
    ),
) -> None:
    """Replace 30s Released previews and dead links via guarded YouTube Official Audio."""
    from .sync import upgrade_released_previews

    summary = asyncio.run(
        upgrade_released_previews(
            db_path=db,
            concurrency=concurrency,
            limit=limit,
            include_failed=include_failed,
            dry_run=dry_run,
            console=console,
        )
    )
    table = Table(title="Upgrade Previews Summary" + (" (Dry Run)" if dry_run else ""))
    table.add_column("Metric", style="cyan")
    table.add_column("Count", justify="right", style="bold")
    table.add_row("Candidates inspected", str(summary.candidates))
    table.add_row("30s previews upgraded", str(summary.upgraded_previews))
    table.add_row("Failed Released rescued", str(summary.rescued_failed))
    table.add_row("No clean YT match", str(summary.no_match))
    table.add_row("Errors", str(summary.errors))
    table.add_row("Landmarks added", f"{summary.landmarks_added:,}")
    console.print(table)

    if summary.sample_matches:
        sample = Table(title="Sample Upgraded Matches")
        sample.add_column("Track")
        sample.add_column("Era")
        sample.add_column("New Dur", justify="right")
        sample.add_column("YouTube Match")
        sample.add_column("Channel")
        for m in summary.sample_matches[:15]:
            sample.add_row(
                m["name"],
                m["era"] or "-",
                f"{m['new_dur']}s",
                m["yt_title"],
                m["yt_channel"],
            )
        console.print(sample)
