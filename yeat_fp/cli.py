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
from .db import FingerprintDB
from .sync import sync_sheet

app = typer.Typer(
    name="yeat-fp",
    help="Shazam-style audio fingerprinter for Yeat's unreleased tracker.",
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


def _fmt_speed(speed: float) -> str:
    if abs(speed - 1.0) < 0.01:
        return ""
    direction = "sped up" if speed > 1.0 else "slowed"
    return f", ~{speed:.2f}x {direction}"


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
        None, "--gid", help="Google Sheet tab GID (default: Unreleased)."
    ),
    categories: Optional[str] = typer.Option(
        None,
        "--categories",
        help="Comma-separated Available Length filter (default: Full,OG File,Edited,Partial,Snippet,Tagged).",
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
) -> None:
    """Fetch the Unreleased sheet and index Yeat tracks (Full, OG File, Edited, Partial, Snippet, Tagged)."""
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
                categories=parsed_cats,
                limit=limit,
                concurrency=concurrency,
                retry_failed=retry_failed,
                force=force,
                prefer_raw=raw,
                keep_audio_dir=keep_audio,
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
    table.add_row("Failed (this run)", str(summary.failed))
    table.add_row("Skipped previous failures", str(summary.skipped_previous_failures))
    table.add_row("Landmarks added", f"{summary.total_landmarks_added:,}")
    console.print(table)


@app.command()
def identify(
    source: str = typer.Argument(
        ..., help="Path to local audio/video file, pillows.su/imgur.gg link, or audio URL."
    ),
    db: Optional[Path] = typer.Option(
        None, "--db", help="Path to SQLite fingerprint database."
    ),
    top: int = typer.Option(5, "--top", min=1, max=20, help="Max candidates to show."),
    max_seconds: float = typer.Option(
        MAX_QUERY_SECONDS,
        "--max-seconds",
        min=1.0,
        help="Max seconds of query clip to analyze.",
    ),
    speed_search: bool = typer.Option(
        True,
        "--speed-search/--no-speed-search",
        help="Fallback search across sped-up/slowed speeds (0.82x-1.24x) if normal speed fails.",
    ),
    json_out: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Identify an audio/video snippet against the indexed fingerprint database."""
    resolved_db = get_db_path(db)
    if not resolved_db.exists():
        console.print(f"[red]Database not found:[/red] {resolved_db}")
        raise typer.Exit(code=1)

    with YeatFingerprinter(resolved_db) as fp:
        if _is_url(source):
            resp = asyncio.run(
                fp.identify_url(
                    source,
                    top_k=top,
                    max_seconds=max_seconds,
                    speed_search=speed_search,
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
            )

    if json_out:
        typer.echo(json.dumps(resp.to_dict(), indent=2, ensure_ascii=False))
        return

    if not resp.candidates:
        console.print("[yellow]No fingerprint matches found.[/yellow]")
        return

    best = resp.best
    if resp.matched and best is not None:
        speed_note = _fmt_speed(resp.speed_factor)
        clip_note = (
            f", clip {best.link_index}/{best.link_count}"
            if best.link_count > 1
            else ""
        )
        console.print(
            f"[bold green]MATCH:[/bold green] {best.name} "
            f"([cyan]{best.era or 'Unknown Era'}[/cyan]) "
            f"@ [bold]{_fmt_mmss(best.match_time_sec)}[/bold] "
            f"([bold]{_fmt_pct(best.accuracy_pct)}[/bold] match, "
            f"{best.confidence} confidence{speed_note}{clip_note}, {resp.elapsed_ms:.1f} ms)"
        )
        if best.primary_url:
            console.print(f"  Audio: {best.primary_url}", soft_wrap=True)
        if best.sheet_url:
            console.print(f"  Sheet: {best.sheet_url}", soft_wrap=True)
    else:
        console.print(
            f"[yellow]No confident match[/yellow] (query {resp.query_duration_sec:.1f}s, "
            f"{resp.elapsed_ms:.1f} ms). Top candidates:"
        )

    table = Table(show_header=True)
    table.add_column("#", justify="right")
    table.add_column("Track")
    table.add_column("Era")
    table.add_column("Offset", justify="right")
    table.add_column("Match", justify="right")
    table.add_column("Type / Quality")
    table.add_column("Row", justify="right")
    table.add_column("Link")
    for idx, c in enumerate(resp.candidates, start=1):
        avail_label = (
            f"{c.available_length} ({c.link_index}/{c.link_count})"
            if c.link_count > 1
            else c.available_length
        )
        table.add_row(
            str(idx),
            c.name,
            c.era or "-",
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
    """Show indexed track counts, landmark count, and database size."""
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
    table.add_row("Unique Songs", str(data.get("unique_songs", data["indexed_tracks"])))
    table.add_row("Indexed Audio Clips", str(data["indexed_tracks"]))
    table.add_row("Failed Tracks", str(data["failed_tracks"]))
    table.add_row("Total Landmarks", f"{data['total_fingerprints']:,}")
    table.add_row("Last Sync", data["sync_meta"].get("last_sync_at", "Never"))
    for k, v in sorted(data["by_available_length"].items()):
        table.add_row(f"Available Length: {k}", str(v))
    for k, v in sorted(data["by_quality"].items()):
        table.add_row(f"Quality: {k}", str(v))
    for k, v in sorted(data["by_download_source"].items()):
        table.add_row(f"Source: {k}", str(v))
    console.print(table)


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
) -> None:
    """Start the Discord bot (/identify, Identify Song context menu, /stats, /sync)."""
    from .bot import run_bot

    run_bot(db_path=db, guild_id=guild_id, auto_sync_hours=auto_sync_hours)
