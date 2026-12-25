"""Command-line interface for yeat_fp."""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
import time
from pathlib import Path
from typing import Optional

import typer
import typer.core
from rich.console import Console
from rich.table import Table

from .api import IdentifyResponse, YeatFingerprinter
from .config import (
    DEFAULT_CONCURRENCY,
    IDENTIFY_MAX_POSTING,
    MAX_QUERY_SECONDS,
    get_db_path,
)
from .db import DatabaseInUseError, DspVersionMismatchError, FingerprintDB, import_snapshot
from .downloader import DecodeError, DownloadError, parse_timestamp_sec
from .sync import sync_sheet

_MEDIA_EXTS = frozenset(
    {
        ".mp3",
        ".wav",
        ".flac",
        ".m4a",
        ".ogg",
        ".opus",
        ".aac",
        ".alac",
        ".mp4",
        ".mov",
        ".webm",
        ".mkv",
    }
)
_IDENTIFY_ERRORS = (DownloadError, DecodeError, FileNotFoundError, ValueError, RuntimeError)



class _Cli(typer.core.TyperGroup):
    """Every command opens the database, so report an incompatible one in one place."""

    def invoke(self, ctx: typer.Context) -> object:
        try:
            return super().invoke(ctx)
        except DspVersionMismatchError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=1) from exc


app = typer.Typer(
    cls=_Cli,
    name="yeat-fp",
    help="Shazam-style audio fingerprinter for Yeat's unreleased & released tracker.",
    no_args_is_help=True,
)
# Piped output on Windows defaults to cp1252, which can't write many song titles.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure") and not _stream.isatty():
        _stream.reconfigure(encoding="utf-8")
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


def _clean_source_arg(value: str) -> str:
    s = value.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        s = s[1:-1].strip()
    return s


def _expand_identify_sources(sources: list[str], recursive: bool) -> list[str]:
    """Expand file/directory/URL arguments into a flat ordered list of sources."""
    expanded: list[str] = []
    for raw in sources:
        item = _clean_source_arg(raw)
        if not item:
            continue
        if _is_url(item):
            expanded.append(item)
            continue
        p = Path(item)
        if p.is_dir():
            it = p.rglob("*") if recursive else p.iterdir()
            media = sorted(
                (f for f in it if f.is_file() and f.suffix.lower() in _MEDIA_EXTS),
                key=lambda f: str(f).lower(),
            )
            if not media:
                console.print(
                    f"[red]Error:[/red] No supported audio/video files found in directory: {p}"
                )
                raise typer.Exit(code=1)
            expanded.extend(str(f) for f in media)
        else:
            expanded.append(item)
    if not expanded:
        console.print("[red]Error:[/red] No audio/video files or URLs provided.")
        raise typer.Exit(code=1)
    return expanded


def _run_one_identify(
    fp: YeatFingerprinter,
    src: str,
    *,
    top: int,
    max_seconds: float,
    start_sec: float = 0.0,
    speed_search: bool,
    pitch_search: bool,
    timeline: bool,
) -> object:
    if timeline:
        if _is_url(src):
            return asyncio.run(
                fp.identify_timeline_url(
                    src,
                    start_sec=start_sec,
                    speed_search=speed_search,
                    pitch_search=pitch_search,
                )
            )
        p = Path(src)
        if not p.is_file():
            raise FileNotFoundError(f"File not found: {p}")
        return fp.identify_timeline_file(
            p,
            start_sec=start_sec,
            speed_search=speed_search,
            pitch_search=pitch_search,
        )

    if _is_url(src):
        return asyncio.run(
            fp.identify_url(
                src,
                top_k=top,
                max_seconds=max_seconds,
                start_sec=start_sec,
                speed_search=speed_search,
                pitch_search=pitch_search,
            )
        )
    p = Path(src)
    if not p.is_file():
        raise FileNotFoundError(f"File not found: {p}")
    return fp.identify_file(
        p,
        top_k=top,
        max_seconds=max_seconds,
        start_sec=start_sec,
        speed_search=speed_search,
        pitch_search=pitch_search,
    )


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
        help="Comma-separated Available Length filter for Unreleased (default: Full,OG File,Edited,Partial,Snippet,Tagged,Conflicting Sources).",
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
        help="Automatically delete old snippet clips replaced by full leaks or removed from sheet, "
        "once two full syncs in a row don't find them (--limit, --categories and --no-ytdlp don't count).",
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
    sources: list[str] = typer.Argument(
        ...,
        help="One or more local audio/video files, directories, or media URLs.",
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
    timestamp: Optional[str] = typer.Option(
        None,
        "--timestamp",
        "-t",
        help="Start identifying from this offset in seconds or mm:ss (e.g. 45 or 1:30).",
    ),
    speed_search: bool = typer.Option(
        True,
        "--speed-search/--no-speed-search",
        help="Fallback search across sped-up/slowed speeds (0.74x-1.32x).",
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
    recursive: bool = typer.Option(
        False,
        "-r",
        "--recursive",
        help="Recursively scan directories when batch identifying.",
    ),
    show_all: bool = typer.Option(
        False,
        "--all",
        help="Show all raw candidates including low-confidence noise.",
    ),
    json_out: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Identify one or more audio/video snippets, folders, or timelines."""
    resolved_db = get_db_path(db)
    if not resolved_db.exists():
        console.print(f"[red]Database not found:[/red] {resolved_db}")
        raise typer.Exit(code=1)

    try:
        start_sec = parse_timestamp_sec(timestamp)
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1)

    expanded = _expand_identify_sources(sources, recursive=recursive)

    with YeatFingerprinter(resolved_db) as fp:
        if len(expanded) == 1:
            src = expanded[0]
            try:
                res = _run_one_identify(
                    fp,
                    src,
                    top=top,
                    max_seconds=max_seconds,
                    start_sec=start_sec,
                    speed_search=speed_search,
                    pitch_search=pitch_search,
                    timeline=timeline,
                )
            except _IDENTIFY_ERRORS as exc:
                console.print(f"[red]Error:[/red] {exc}")
                raise typer.Exit(code=1)

            if timeline:
                if json_out:
                    typer.echo(json.dumps(res.to_dict(), indent=2, ensure_ascii=False))  # type: ignore[attr-defined]
                    return

                from_note = f" from {_fmt_mmss(res.start_sec)}" if res.start_sec > 0 else ""  # type: ignore[attr-defined]
                if not res.segments:  # type: ignore[attr-defined]
                    console.print(
                        f"[yellow]No confident matches found across {res.duration_sec:.1f}s{from_note} ({res.elapsed_ms:.0f} ms).[/yellow]"  # type: ignore[attr-defined]
                    )
                    return

                console.print(
                    f"[bold green]TIMELINE:[/bold green] {len(res.segments)} song(s) found across "  # type: ignore[attr-defined]
                    f"{_fmt_mmss(res.duration_sec)}{from_note} ({res.elapsed_ms:.0f} ms)"  # type: ignore[attr-defined]
                )
                table = Table(show_header=True)
                table.add_column("Window")
                table.add_column("Track")
                table.add_column("Era")
                table.add_column("Match", justify="right")
                table.add_column("Tab / Row")
                table.add_column("Sheet Link")
                for seg in res.segments:  # type: ignore[attr-defined]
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

            _print_identify_response(res, json_out=json_out, show_all=show_all)  # type: ignore[arg-type]
            return

        # Batch mode: reuse one YeatFingerprinter across all items
        batch_rows: list[dict[str, object]] = []
        for src in expanded:
            try:
                res = _run_one_identify(
                    fp,
                    src,
                    top=top,
                    max_seconds=max_seconds,
                    start_sec=start_sec,
                    speed_search=speed_search,
                    pitch_search=pitch_search,
                    timeline=timeline,
                )
                batch_rows.append(
                    {"source": src, "ok": True, "result": res, "error": None}
                )
            except _IDENTIFY_ERRORS as exc:
                batch_rows.append(
                    {"source": src, "ok": False, "result": None, "error": str(exc)}
                )

    if json_out:
        payload = [
            {
                "source": row["source"],
                "ok": row["ok"],
                "result": row["result"].to_dict() if row["result"] is not None else None,  # type: ignore[union-attr]
                "error": row["error"],
            }
            for row in batch_rows
        ]
        typer.echo(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    if timeline:
        table = Table(title=f"Batch Timeline ({len(batch_rows)} items)")
        table.add_column("Source")
        table.add_column("Songs Found", justify="right")
        table.add_column("Summary")
        table.add_column("Time", justify="right")
        for row in batch_rows:
            src_label = str(row["source"]) if _is_url(str(row["source"])) else Path(str(row["source"])).name
            if not row["ok"] or row["result"] is None:
                table.add_row(src_label, "-", f"[red]Error: {row['error']}[/red]", "-")
                continue
            tl = row["result"]
            segs = tl.segments  # type: ignore[attr-defined]
            if not segs:
                table.add_row(src_label, "0", "[yellow]No match[/yellow]", f"{tl.elapsed_ms:.0f} ms")  # type: ignore[attr-defined]
            else:
                names = ", ".join(s.match.name for s in segs[:4])
                if len(segs) > 4:
                    names += f", +{len(segs) - 4} more"
                table.add_row(src_label, str(len(segs)), names, f"{tl.elapsed_ms:.0f} ms")  # type: ignore[attr-defined]
        console.print(table)
        return

    table = Table(title=f"Batch Identify ({len(batch_rows)} items)")
    table.add_column("Source")
    table.add_column("Match")
    table.add_column("Era")
    table.add_column("Sheet")
    table.add_column("Song @", justify="right")
    table.add_column("Clip @", justify="right")
    table.add_column("Acc", justify="right")
    table.add_column("Time", justify="right")
    for row in batch_rows:
        src_label = str(row["source"]) if _is_url(str(row["source"])) else Path(str(row["source"])).name
        if not row["ok"] or row["result"] is None:
            table.add_row(
                src_label, f"[red]Error: {row['error']}[/red]", "-", "-", "-", "-", "-", "-"
            )
            continue
        resp = row["result"]
        if resp.matched and resp.best is not None:  # type: ignore[attr-defined]
            b = resp.best  # type: ignore[attr-defined]
            clip_at = _fmt_mmss(resp.clip_offset_sec) if resp.clip_offset_sec >= 1.0 else "-"  # type: ignore[attr-defined]
            mods = _fmt_modifiers(resp.speed_factor, resp.pitch_semitones)  # type: ignore[attr-defined]
            table.add_row(
                src_label,
                f"[green]{b.name}[/green]{mods}",
                b.era or "-",
                b.sheet_tab or "Unreleased",
                _fmt_mmss(b.match_time_sec),
                clip_at,
                _fmt_pct(b.accuracy_pct),
                f"{resp.elapsed_ms:.0f} ms",  # type: ignore[attr-defined]
            )
        else:
            table.add_row(
                src_label,
                "[yellow]No confident match[/yellow]",
                "-",
                "-",
                "-",
                "-",
                "-",
                f"{resp.elapsed_ms:.0f} ms",  # type: ignore[attr-defined]
            )
    console.print(table)


def _print_identify_response(
    resp: IdentifyResponse, *, json_out: bool, show_all: bool = False
) -> None:
    if json_out:
        typer.echo(json.dumps(resp.to_dict(), indent=2, ensure_ascii=False))
        return

    if not resp.candidates:
        console.print("[yellow]No fingerprint matches found.[/yellow]")
        return

    best = resp.best
    if resp.matched and best is not None:
        mod_note = _fmt_modifiers(resp.speed_factor, resp.pitch_semitones)
        clip_note = (
            f", clip {best.link_index}/{best.link_count}"
            if best.link_count > 1
            else ""
        )
        offset_note = (
            f", from {_fmt_mmss(resp.clip_offset_sec)} in clip"
            if resp.clip_offset_sec >= 1.0
            else ""
        )
        tab_badge = f" [{best.sheet_tab or 'Unreleased'}]"
        console.print(
            f"[bold green]MATCH:[/bold green] {best.name} "
            f"([cyan]{best.era or 'Unknown Era'}[/cyan]){tab_badge} "
            f"@ [bold]{_fmt_mmss(best.match_time_sec)}[/bold] "
            f"([bold]{_fmt_pct(best.accuracy_pct)}[/bold] match, "
            f"{best.confidence} confidence{mod_note}{clip_note}{offset_note}, {resp.elapsed_ms:.1f} ms)"
        )
        if best.primary_url:
            console.print(f"  Audio: {best.primary_url}", soft_wrap=True)
        if best.sheet_url:
            console.print(
                f"  Sheet ({best.sheet_tab or 'Unreleased'}): {best.sheet_url}",
                soft_wrap=True,
            )
        if show_all:
            display_cands = list(resp.candidates)
        else:
            display_cands = [
                best,
                *[c for c in resp.candidates[1:] if c.accuracy_pct >= 10.0],
            ]
            if len(display_cands) <= 1:
                return
    else:
        if show_all:
            display_cands = list(resp.candidates)
        else:
            display_cands = [c for c in resp.candidates if c.accuracy_pct >= 5.0]
        if not display_cands:
            console.print(
                f"[yellow]No confident match[/yellow] (query {resp.query_duration_sec:.1f}s, "
                f"{resp.elapsed_ms:.1f} ms)."
            )
            return
        console.print(
            f"[yellow]No confident match[/yellow] (query {resp.query_duration_sec:.1f}s, "
            f"{resp.elapsed_ms:.1f} ms). Top candidates:"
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
    for idx, c in enumerate(display_cands, start=1):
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
        None, "--api-key", help="Optional X-API-Key header required on /identify, /stats, and /api/*."
    ),
    allowed_origins: Optional[str] = typer.Option(
        None,
        "--allowed-origins",
        help="Comma-separated public addresses of reverse proxies in front of the server, e.g. http://yeat.lan.",
    ),
    open_browser: bool = typer.Option(
        False, "--open", "-o", help="Open the Web GUI in your default browser on startup."
    ),
) -> None:
    """Start the self-hosted Web GUI and FastAPI HTTP server."""
    import os
    import threading
    import webbrowser

    import uvicorn

    from .server import create_app

    resolved_db = get_db_path(db)
    FingerprintDB(resolved_db).close()  # stop here, before the browser opens, if it can't be used
    effective_key = (
        api_key if api_key is not None else os.environ.get("YEAT_FP_API_KEY", "").strip()
    )
    display_host = "localhost" if host in {"0.0.0.0", "::", "127.0.0.1", "::1"} else host
    url = f"http://{display_host}:{port}"
    auth_label = "X-API-Key required" if effective_key else "open (local)"
    console.print(
        f"[bold magenta]Yeat Fingerprinter Web GUI:[/bold magenta] {url}  "
        f"[dim](DB: {resolved_db}, auth: {auth_label})[/dim]"
    )

    if open_browser:
        timer = threading.Timer(0.8, lambda: webbrowser.open(url))
        timer.daemon = True
        timer.start()

    fastapi_app = create_app(
        db_path=resolved_db,
        api_key=api_key,
        allowed_origins=allowed_origins.split(",") if allowed_origins is not None else None,
    )
    uvicorn.run(fastapi_app, host=host, port=port)


@app.command("export-db")
def export_db(
    out: Path = typer.Argument(
        ..., help="Output path (.db.xz smallest, .zip universal, or raw .db)."
    ),
    db: Optional[Path] = typer.Option(
        None, "--db", help="Source SQLite fingerprint database."
    ),
    lzma_zip: bool = typer.Option(
        False,
        "--lzma/--deflate",
        help="For .zip exports, use LZMA compression (smaller) instead of DEFLATE (universal OS unzip).",
    ),
) -> None:
    """Export a clean compressed snapshot (.db.xz, .zip, or .db) for sharing."""
    resolved_db = get_db_path(db)
    if not resolved_db.exists():
        console.print(f"[red]Database not found:[/red] {resolved_db}")
        raise typer.Exit(code=1)
    with console.status(f"Exporting snapshot to {out}..."):
        with FingerprintDB(resolved_db) as fp_db:
            info = fp_db.export_snapshot(
                out, zip_compression="lzma" if lzma_zip else "deflated"
            )
    console.print(f"[green]Exported snapshot:[/green] {info['out_path']} ({info['size_mb']} MB)")


@app.command("import-db")
def import_db(
    source: str = typer.Argument(..., help="Local .db.xz/.zip/.db file or HTTP(S) URL."),
    db: Optional[Path] = typer.Option(
        None, "--db", help="Destination SQLite fingerprint database."
    ),
) -> None:
    """Import a pre-built snapshot (.db.xz, .zip, or .db) and build its fast mmap index."""
    resolved_db = get_db_path(db)
    try:
        with console.status(f"Importing snapshot into {resolved_db}..."):
            info = import_snapshot(source, resolved_db)
    except (DatabaseInUseError, ValueError) as exc:
        console.print(f"[red]Import failed:[/red] {exc}")
        raise typer.Exit(code=1)
    console.print(
        f"[green]Imported DB:[/green] {info['unique_songs']} songs, "
        f"{info['indexed_tracks']} clips, {info['total_fingerprints']:,} landmarks "
        f"(DB {info['db_size_mb']} MB + mmap {info['fast_index_size_mb']} MB)"
    )
    if info["backup_path"]:
        console.print(f"[dim]The previous database was kept as {info['backup_path']}[/dim]")


@app.command("update")
def update_repo(
    check_only: bool = typer.Option(
        False, "--check-only", help="Only check for updates without pulling."
    ),
    no_deps: bool = typer.Option(
        False, "--no-deps", help="Skip reinstalling Python dependencies if pyproject.toml changed."
    ),
    quiet: bool = typer.Option(
        False, "--quiet", help="Suppress informational output when already up to date."
    ),
    startup: bool = typer.Option(
        False,
        "--startup",
        help="Launcher startup mode: honors YEAT_FP_AUTO_UPDATE and always exits 0.",
    ),
) -> None:
    """Check for or safely fast-forward pull updates from the git repository."""
    from .updater import apply_update, check_for_updates, is_auto_update_enabled

    if startup:
        if not is_auto_update_enabled():
            return
        result = apply_update(install_deps=not no_deps)
        if result.updated:
            console.print(f"[green]{result.message}[/green]")
        elif result.skipped_reason == "dirty_worktree":
            console.print(f"[yellow]{result.message}[/yellow]")
        elif result.skipped_reason == "not_git_repo" and not quiet:
            console.print(f"[dim]{result.message}[/dim]")
        return

    if check_only:
        status = check_for_updates()
        if not status.is_git_repo:
            console.print("[yellow]Not a git clone — clone with git for automatic updates.[/yellow]")
            return
        if not status.git_available:
            console.print(f"[red]Error:[/red] {status.error}")
            raise typer.Exit(code=1)
        if status.error and status.commits_behind == 0:
            console.print(f"[red]Update check failed:[/red] {status.error}")
            raise typer.Exit(code=1)
        if status.update_available:
            console.print(
                f"[cyan]Update available:[/cyan] {status.commits_behind} commit(s) behind {status.upstream} "
                f"({status.current_commit} -> {status.remote_commit})"
            )
            for subj in status.behind_subjects:
                console.print(f"  - {subj}")
        elif not quiet:
            console.print(
                f"[green]Up to date[/green] ({status.branch} @ {status.current_commit})"
            )
        return

    result = apply_update(install_deps=not no_deps)
    if result.error and result.skipped_reason not in {"not_git_repo", "up_to_date"}:
        console.print(f"[red]Update failed:[/red] {result.error}")
        raise typer.Exit(code=1)
    if result.updated:
        console.print(f"[green]{result.message}[/green]")
        if result.restart_required:
            console.print("[yellow]Restart the server/launcher to load updated Python code.[/yellow]")
    elif result.skipped_reason == "up_to_date":
        if not quiet:
            console.print("[green]Already up to date.[/green]")
    elif result.message:
        console.print(f"[yellow]{result.message}[/yellow]")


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
        help="Optional interval in hours to automatically sync new tracks from the sheet.",
    ),
    log_channel_id: Optional[int] = typer.Option(
        None,
        "--log-channel-id",
        help="Optional Discord log channel ID to post DB additions/prunes after sync.",
    ),
) -> None:
    """Start the Discord bot (/identify, /timeline, Identify Song, /stats, /sync)."""
    from .bot import run_bot

    run_bot(
        db_path=db,
        guild_id=guild_id,
        auto_sync_hours=auto_sync_hours,
        log_channel_id=log_channel_id,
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
    skip_leaked_exports: bool = typer.Option(
        True,
        "--skip-leaked-exports/--no-skip-leaked-exports",
        help="Skip Released tracks that already have a leaked Master (or leaked mp3cut.net file for Alivë/4L/Trëndi).",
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
            skip_leaked_exports=skip_leaked_exports,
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
    if res.get("deduped_released", 0) > 0:
        table.add_row("Duplicate Released pruned", "-", str(res["deduped_released"]))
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
    include_unlinked: bool = typer.Option(
        False,
        "--include-unlinked",
        help="Also search YouTube Official Audio for Spotify/Apple-only Released tracks.",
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
            include_unlinked=include_unlinked,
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
    if include_unlinked or summary.rescued_unlinked > 0:
        table.add_row("Spotify/Apple-only rescued", str(summary.rescued_unlinked))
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


@app.command()
def doctor(
    db: Optional[Path] = typer.Option(
        None, "--db", help="Path to SQLite fingerprint database."
    ),
    json_out: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Check external tools, DB bloat, index health/skew, and warm lookup speed."""
    import numpy as np

    resolved_db = get_db_path(db)
    report: dict[str, object] = {
        "ffmpeg_available": bool(shutil.which("ffmpeg")),
        "ytdlp_available": bool(shutil.which("yt-dlp")),
        "db_path": str(resolved_db),
        "db_exists": resolved_db.is_file(),
    }

    if resolved_db.is_file():
        with FingerprintDB(resolved_db) as fp_db:
            st = fp_db.stats()
            with fp_db._lock:
                page_size = int(fp_db.conn.execute("PRAGMA page_size").fetchone()[0])
                freelist = int(fp_db.conn.execute("PRAGMA freelist_count").fetchone()[0])
                user_version = int(fp_db.conn.execute("PRAGMA user_version").fetchone()[0])
                short_previews = int(
                    fp_db.conn.execute(
                        "SELECT COUNT(*) FROM tracks "
                        "WHERE sheet_tab = 'Released' AND status = 'indexed' "
                        "AND download_source = 'ytdlp' AND duration_sec <= 35.0"
                    ).fetchone()[0]
                )
                sample_row = fp_db.conn.execute(
                    "SELECT id FROM tracks WHERE status = 'indexed' AND duration_sec > 20.0 LIMIT 1"
                ).fetchone()
            fast_idx = fp_db._acquire_fast_index()
            posting_stats: dict[str, object] = {}
            warm_ms: float | None = None
            warm_lms = 0
            if fast_idx is not None:
                try:
                    counts = (
                        fast_idx.offsets[1:].astype(np.int64)
                        - fast_idx.offsets[:-1].astype(np.int64)
                    )
                    if counts.size:
                        posting_stats = {
                            "p50": round(float(np.percentile(counts, 50)), 1),
                            "p99": round(float(np.percentile(counts, 99)), 1),
                            "max": int(counts.max()),
                        }
                    if sample_row is not None and fast_idx.track_t.size > 0:
                        tid = int(sample_row[0])
                        hit_pos = np.flatnonzero((fast_idx.track_t >> np.uint32(16)) == tid)
                        if hit_pos.size > 0:
                            hit_t = (fast_idx.track_t[hit_pos] & np.uint32(0xFFFF)).astype(np.int32)
                            order = np.argsort(hit_t)
                            mid = order.size // 3
                            pick = order[mid : mid + 1500]
                            if pick.size == 0:
                                pick = order[: min(1500, order.size)]
                            sel = hit_pos[pick]
                            t_sel = hit_t[pick]
                            h_idx = np.searchsorted(fast_idx.offsets[1:], sel, side="right")
                            q_arr = np.column_stack(
                                (fast_idx.uniq_hashes[h_idx].astype(np.int64), t_sel.astype(np.int64))
                            )
                            warm_lms = int(len(q_arr))
                            # Two warmups then timed lookup using production cap
                            for _ in range(2):
                                _ = fast_idx.query_top_tracks(
                                    q_arr, raw_limit=10, max_posting=IDENTIFY_MAX_POSTING
                                )
                            t0 = time.perf_counter()
                            _ = fast_idx.query_top_tracks(
                                q_arr, raw_limit=10, max_posting=IDENTIFY_MAX_POSTING
                            )
                            warm_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                finally:
                    fast_idx.release()

            report.update(
                {
                    "db_size_mb": st["db_size_mb"],
                    "freelist_mb": round(freelist * page_size / (1024 * 1024), 2),
                    "user_version": user_version,
                    "unique_songs": st["unique_songs"],
                    "indexed_tracks": st["indexed_tracks"],
                    "failed_tracks": st["failed_tracks"],
                    "total_fingerprints": st["total_fingerprints"],
                    "short_ytdlp_previews": short_previews,
                    "fast_index_ready": st["fast_index_ready"],
                    "fast_index_version": st["fast_index_version"],
                    "fast_index_size_mb": st["fast_index_size_mb"],
                    "fast_index_unique_hashes": st["fast_index_unique_hashes"],
                    "posting_list": posting_stats,
                    "warm_lookup_ms": warm_ms,
                    "warm_lookup_landmarks": warm_lms,
                }
            )

    if json_out:
        typer.echo(json.dumps(report, indent=2, ensure_ascii=False))
        return

    table = Table(title=f"yeat_fp Doctor ({resolved_db})")
    table.add_column("Check", style="cyan")
    table.add_column("Value", justify="right", style="bold")
    table.add_row("ffmpeg on PATH", "[green]yes[/green]" if report["ffmpeg_available"] else "[red]no[/red]")
    table.add_row("yt-dlp on PATH", "[green]yes[/green]" if report["ytdlp_available"] else "[yellow]no[/yellow]")
    if not report["db_exists"]:
        table.add_row("Database", "[red]missing[/red]")
        console.print(table)
        return

    table.add_row("DB Size", f"{report['db_size_mb']} MB")
    table.add_row("SQLite Freelist Bloat", f"{report['freelist_mb']} MB")
    table.add_row("Schema user_version", str(report["user_version"]))
    table.add_row("Indexed / Unique Songs", f"{report['indexed_tracks']} / {report['unique_songs']}")
    table.add_row("Failed Tracks", str(report["failed_tracks"]))
    table.add_row("<=35s Released ytdlp previews", str(report["short_ytdlp_previews"]))
    table.add_row("Total Landmarks", f"{report['total_fingerprints']:,}")
    if report["fast_index_ready"]:
        table.add_row(
            "Fast Mmap Index",
            f"Ready (CSR v{report['fast_index_version']}, {report['fast_index_size_mb']} MB, "
            f"{report['fast_index_unique_hashes']:,} uniq)",
        )
    else:
        table.add_row("Fast Mmap Index", "[yellow]Not built[/yellow]")
    ps = report.get("posting_list")
    if isinstance(ps, dict) and ps:
        table.add_row("Posting List (p50 / p99 / max)", f"{ps['p50']} / {ps['p99']} / {ps['max']}")
    if report.get("warm_lookup_ms") is not None:
        table.add_row(
            f"Warm Lookup ({report['warm_lookup_landmarks']} lms)",
            f"{report['warm_lookup_ms']} ms",
        )
    console.print(table)


@app.command()
def search(
    query: str = typer.Argument(
        ..., help="Title, alt-name, era, notes, or URL substring (accent-insensitive)."
    ),
    tab: Optional[str] = typer.Option(
        None, "--tab", help="Optional tab filter: released or unreleased."
    ),
    status: str = typer.Option(
        "indexed",
        "--status",
        help="Track status filter: indexed, failed, or all.",
    ),
    limit: int = typer.Option(
        25, "--limit", min=1, max=200, help="Max results to return."
    ),
    db: Optional[Path] = typer.Option(
        None, "--db", help="Path to SQLite fingerprint database."
    ),
    json_out: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Search tracks in the fingerprint database without writing raw SQL."""
    resolved_db = get_db_path(db)
    if not resolved_db.exists():
        console.print(f"[red]Database not found:[/red] {resolved_db}")
        raise typer.Exit(code=1)

    with FingerprintDB(resolved_db) as fp_db:
        rows = fp_db.search_tracks(query, tab=tab, status=status, limit=limit)

    if json_out:
        typer.echo(json.dumps(rows, indent=2, ensure_ascii=False))
        return

    if not rows:
        console.print(f"[yellow]No tracks matched '{query}'.[/yellow]")
        return

    table = Table(title=f"Search: {query} ({len(rows)} shown)")
    table.add_column("Tab")
    table.add_column("Row", justify="right")
    table.add_column("Track")
    table.add_column("Era")
    table.add_column("Avail / Source")
    table.add_column("Length", justify="right")
    table.add_column("Link")
    for r in rows:
        avail_src = (
            f"{r['available_length'] or '-'} · {r['download_source'] or r['status']}"
        )
        length = r["track_length"] or (
            _fmt_mmss(float(r["duration_sec"])) if r.get("duration_sec") else "-"
        )
        table.add_row(
            str(r["sheet_tab"]),
            f"#{r['sheet_row']}" if r["sheet_row"] else "-",
            str(r["name"]),
            str(r["era"] or "-"),
            avail_src,
            length,
            str(r["primary_url"] or r["sheet_url"] or "-"),
        )
    console.print(table)


@app.command()
def failed(
    tab: Optional[str] = typer.Option(
        None, "--tab", help="Optional tab filter: released or unreleased."
    ),
    limit: int = typer.Option(
        50, "--limit", min=1, max=500, help="Max failed tracks to show."
    ),
    db: Optional[Path] = typer.Option(
        None, "--db", help="Path to SQLite fingerprint database."
    ),
    json_out: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """List tracks that failed to download or decode during sync."""
    resolved_db = get_db_path(db)
    if not resolved_db.exists():
        console.print(f"[red]Database not found:[/red] {resolved_db}")
        raise typer.Exit(code=1)

    with FingerprintDB(resolved_db) as fp_db:
        rows = fp_db.list_failed_tracks(limit=limit, tab=tab)

    if json_out:
        typer.echo(json.dumps(rows, indent=2, ensure_ascii=False))
        return

    if not rows:
        console.print("[green]No failed tracks found.[/green]")
        return

    table = Table(title=f"Failed Tracks ({len(rows)} shown)")
    table.add_column("Tab")
    table.add_column("Row", justify="right")
    table.add_column("Track")
    table.add_column("Era")
    table.add_column("Error")
    for r in rows:
        err = " ".join(str(r.get("error_message") or "").split())
        if len(err) > 120:
            err = err[:117].rstrip() + "..."
        table.add_row(
            str(r.get("sheet_tab") or "Unreleased"),
            f"#{r['sheet_row']}" if r.get("sheet_row") else "-",
            str(r.get("name") or ""),
            str(r.get("era") or "-"),
            err,
        )
    console.print(table)
