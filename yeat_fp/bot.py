"""Discord Cog and standalone bot for Yeat unreleased song identification."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks

from .api import IdentifyResponse, TimelineResponse, YeatFingerprinter
from .config import MAX_DOWNLOAD_BYTES, MAX_QUERY_SECONDS, get_db_path, load_env
from .db import _norm_clean_title
from .sync import SyncSummary, sync_sheet

logger = logging.getLogger(__name__)
_URL_RE = re.compile(r"https?://[^\s<>|`]+")


def extract_first_url(text: str) -> str | None:
    """Extract the first HTTP(S) URL from message text and strip trailing punctuation."""
    match = _URL_RE.search(text or "")
    if not match:
        return None
    cleaned = match.group(0).rstrip(").,;!?]}>\"'|`")
    return cleaned or None


def _fmt_error_msg(prefix: str, exc: Exception, max_err_chars: int = 350) -> str:
    """Format an exception message safely under Discord's 2,000-character limit."""
    detail = " ".join(str(exc).replace("`", "'").split())
    if len(detail) > max_err_chars:
        detail = detail[: max_err_chars - 3].rstrip() + "..."
    return f"{prefix}: `{detail or type(exc).__name__}`"


def _fmt_mmss(seconds: float) -> str:
    secs = max(0, int(round(seconds)))
    return f"{secs // 60}:{secs % 60:02d}"


def _fmt_pct(pct: float) -> str:
    if pct >= 99.95:
        return "100%"
    return f"{pct:.1f}%"


def _truncate(text: str, limit: int) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3].rstrip() + "..."


def _truncate_lines(lines: list[str], limit: int) -> str:
    """Join lines with newlines and truncate cleanly without collapsing line breaks."""
    out: list[str] = []
    total = 0
    for line in lines:
        cleaned = " ".join(line.split())
        if not cleaned:
            continue
        add_len = len(cleaned) + (1 if out else 0)
        if total + add_len <= limit:
            out.append(cleaned)
            total += add_len
        elif not out:
            return cleaned[: max(0, limit - 3)].rstrip() + "..."
        else:
            if total + 4 <= limit:
                out.append("...")
            break
    return "\n".join(out)


def build_identify_embed(response: IdentifyResponse) -> discord.Embed:
    """Format an IdentifyResponse into a concise Discord Embed."""
    best = response.best
    if response.matched and best is not None:
        embed = discord.Embed(
            title=_truncate(best.name, 256),
            url=best.primary_url or None,
            color=discord.Color.green()
            if best.confidence == "high"
            else discord.Color.teal(),
        )
        embed.add_field(name="Era", value=best.era or "Unknown", inline=True)
        embed.add_field(
            name="Sheet", value=best.sheet_tab or "Unreleased", inline=True
        )
        ts_value = _fmt_mmss(best.match_time_sec)
        if response.clip_offset_sec >= 1.0:
            ts_value += f" (clip {_fmt_mmss(response.clip_offset_sec)})"
        embed.add_field(
            name="Timestamp", value=ts_value, inline=True
        )
        acc_text = f"{_fmt_pct(best.accuracy_pct)} ({best.confidence.title()})"
        mod_parts: list[str] = []
        if abs(response.speed_factor - 1.0) >= 0.01:
            direction = "sped up" if response.speed_factor > 1.0 else "slowed"
            mod_parts.append(f"~{response.speed_factor:.2f}x {direction}")
        if abs(response.pitch_semitones) >= 0.5:
            sign = "+" if response.pitch_semitones > 0 else ""
            mod_parts.append(f"~{sign}{response.pitch_semitones:.0f} st pitched")
        if mod_parts:
            acc_text += ", " + ", ".join(mod_parts)
        embed.add_field(name="Accuracy", value=acc_text, inline=True)
        avail_text = f"{best.available_length or '-'} · {best.quality or '-'}"
        if best.link_count > 1:
            avail_text += f" (Clip {best.link_index}/{best.link_count})"
        embed.add_field(
            name="Availability",
            value=avail_text,
            inline=True,
        )
        embed.add_field(
            name="Track Length", value=best.track_length or "Unknown", inline=True
        )
        leak_info = best.leak_date or "-"
        if best.og_file_leak_date and best.og_file_leak_date != "N/A":
            leak_info = f"{leak_info} (OG: {best.og_file_leak_date})"
        date_label = (
            "Release Date"
            if (best.sheet_tab or "Unreleased") == "Released"
            else "Leak Date"
        )
        embed.add_field(name=date_label, value=_truncate(leak_info, 256), inline=True)

        link_parts: list[str] = []
        if best.primary_url:
            clip_lbl = (
                f"Matched Clip ({best.link_index}/{best.link_count})"
                if best.link_count > 1
                else "Audio"
            )
            link_parts.append(f"[{clip_lbl}]({best.primary_url})")
        if best.sheet_url:
            tab_label = best.sheet_tab or "Unreleased"
            row_label = f"Row #{best.sheet_row}" if best.sheet_row else "Row"
            link_parts.append(f"[{tab_label} {row_label}]({best.sheet_url})")
        if link_parts:
            embed.add_field(
                name="Links", value=" · ".join(link_parts), inline=False
            )

        if best.notes:
            embed.add_field(
                name="Notes", value=_truncate(best.notes, 300), inline=False
            )

        close_others = [
            c
            for c in response.candidates[1:4]
            if c.accuracy_pct >= 12.0
        ]
        if close_others:
            lines = [
                f"• [{_truncate(c.name, 60)}]({c.primary_url}) ({c.era or '?'}, {c.sheet_tab or 'Unreleased'}, {_fmt_pct(c.accuracy_pct)})"
                if c.primary_url
                else f"• {_truncate(c.name, 60)} ({c.era or '?'}, {c.sheet_tab or 'Unreleased'}, {_fmt_pct(c.accuracy_pct)})"
                for c in close_others
            ]
            embed.add_field(
                name="Other Close Versions",
                value=_truncate_lines(lines, 1000),
                inline=False,
            )

        embed.set_footer(
            text=f"Query {response.query_duration_sec:.1f}s · {response.elapsed_ms:.0f} ms"
        )
        return embed

    embed = discord.Embed(
        title="No Confident Match Found",
        description=(
            "Could not confidently match this clip to an indexed Yeat track."
        ),
        color=discord.Color.orange(),
    )
    low_cands = [c for c in response.candidates[:3] if c.accuracy_pct >= 5.0]
    if low_cands:
        lines = [
            f"• {_truncate(c.name, 60)} ({c.era or '?'}, {c.sheet_tab or 'Unreleased'}, {_fmt_pct(c.accuracy_pct)})"
            for c in low_cands
        ]
        embed.add_field(
            name="Closest Candidates (Low Confidence)",
            value=_truncate_lines(lines, 1000),
            inline=False,
        )
    embed.set_footer(
        text=f"Query {response.query_duration_sec:.1f}s · {response.elapsed_ms:.0f} ms"
    )
    return embed


def build_timeline_embed(response: TimelineResponse) -> discord.Embed:
    """Format a multi-song TimelineResponse into a concise Discord Embed."""
    if not response.segments:
        embed = discord.Embed(
            title="No Songs Matched in Timeline",
            description="Could not confidently match any segments in this recording.",
            color=discord.Color.orange(),
        )
        embed.set_footer(
            text=f"Scanned {_fmt_mmss(response.duration_sec)} · {response.elapsed_ms:.0f} ms"
        )
        return embed

    lines: list[str] = []
    for seg in response.segments:
        m = seg.match
        mods: list[str] = []
        if abs(seg.speed_factor - 1.0) >= 0.01:
            mods.append(f"~{seg.speed_factor:.2f}x")
        if abs(seg.pitch_semitones) >= 0.5:
            sign = "+" if seg.pitch_semitones > 0 else ""
            mods.append(f"{sign}{seg.pitch_semitones:.0f}st")
        mod_txt = f" ({', '.join(mods)})" if mods else ""
        tab = m.sheet_tab or "Unreleased"
        link_txt = f" · [Sheet]({m.sheet_url})" if m.sheet_url else ""
        lines.append(
            f"`{_fmt_mmss(seg.start_sec)} – {_fmt_mmss(seg.end_sec)}` "
            f"**{_truncate(m.name, 55)}**{mod_txt} · {m.era or '?'} · {tab} · "
            f"{_fmt_pct(m.accuracy_pct)}{link_txt}"
        )

    desc = "\n".join(lines)
    if len(desc) > 4000:
        desc = desc[:3990].rsplit("\n", 1)[0] + "\n..."

    embed = discord.Embed(
        title=f"Timeline ({len(response.segments)} song{'s' if len(response.segments) != 1 else ''})",
        description=desc,
        color=discord.Color.green(),
    )
    embed.set_footer(
        text=f"Duration {_fmt_mmss(response.duration_sec)} · {response.elapsed_ms:.0f} ms"
    )
    return embed


def build_sync_log_embed(summary: SyncSummary) -> discord.Embed | None:
    """Build a DB changelog embed for log channels when tracks are added or pruned."""
    if summary.newly_indexed == 0 and summary.pruned_stale == 0:
        return None

    pruned_snippet_titles = {
        _norm_clean_title(t.get("name", ""))
        for t in summary.pruned_stale_tracks
        if (t.get("available_length") or "") in {"Snippet", "Partial", "Tagged"}
    }
    replaced_full: list[dict[str, object]] = []
    added_db: list[dict[str, object]] = []
    replaced_norms: set[str] = set()

    for t in summary.newly_indexed_tracks:
        norm = _norm_clean_title(str(t.get("name") or ""))
        if (
            norm
            and norm in pruned_snippet_titles
            and (t.get("available_length") or "") in {"Full", "OG File", "Released"}
        ):
            replaced_full.append(t)
            replaced_norms.add(norm)
        else:
            added_db.append(t)

    removed_other = [
        t
        for t in summary.pruned_stale_tracks
        if _norm_clean_title(str(t.get("name") or "")) not in replaced_norms
    ]

    def _fmt_lines(items: list[dict[str, object]], cap: int = 15) -> str:
        lines: list[str] = []
        for item in items[:cap]:
            name = _truncate(str(item.get("name") or "Unknown"), 60)
            era = str(item.get("era") or "?")
            tab = str(item.get("sheet_tab") or "Unreleased")
            avail = str(item.get("available_length") or "-")
            url = str(item.get("primary_url") or "")
            label = f"[{name}]({url})" if url else f"**{name}**"
            lines.append(f"• {label} ({era} · {tab} · {avail})")
        if len(items) > cap:
            lines.append(f"… and {len(items) - cap} more")
        return _truncate_lines(lines, 1000)

    embed = discord.Embed(
        title="Fingerprint DB Sync Log",
        color=discord.Color.blurple(),
    )
    if replaced_full:
        embed.add_field(
            name=f"Replaced Snippets -> Full ({len(replaced_full)})",
            value=_fmt_lines(replaced_full),
            inline=False,
        )
    if added_db:
        embed.add_field(
            name=f"Added to DB ({len(added_db)})",
            value=_fmt_lines(added_db),
            inline=False,
        )
    if removed_other:
        embed.add_field(
            name=f"Removed / Pruned ({len(removed_other)})",
            value=_fmt_lines(removed_other, cap=10),
            inline=False,
        )
    if not replaced_full and not added_db and not removed_other:
        embed.description = (
            f"Indexed **{summary.newly_indexed}** clip(s), "
            f"pruned **{summary.pruned_stale}** stale clip(s)."
        )

    footer_parts = [
        f"+{summary.newly_indexed} indexed",
        f"-{summary.pruned_stale} pruned",
        f"+{summary.total_landmarks_added:,} landmarks",
        f"{summary.failed} failed",
    ]
    embed.set_footer(text=" · ".join(footer_parts))
    return embed


class YeatIdentifyCog(commands.Cog):
    """Drop-in discord.py Cog adding /identify, /timeline, Identify Song, /stats, and /sync."""

    def __init__(
        self,
        bot: commands.Bot,
        db_path: Path | str | None = None,
        auto_sync_hours: float | None = None,
        log_channel_id: int | None = None,
    ) -> None:
        self.bot = bot
        self.db_path = get_db_path(db_path)
        self.fp = YeatFingerprinter(self.db_path)
        self.auto_sync_hours = auto_sync_hours
        self.log_channel_id = log_channel_id
        self._sync_lock = asyncio.Lock()
        self._query_sem = asyncio.Semaphore(4)
        self._ctx_menu = app_commands.ContextMenu(
            name="Identify Song", callback=self._identify_message_ctx
        )
        self._auto_sync_loop: tasks.Loop | None = None
        if auto_sync_hours is not None and auto_sync_hours > 0:
            self._auto_sync_loop = tasks.loop(hours=auto_sync_hours)(
                self._run_background_sync
            )

    async def cog_load(self) -> None:
        self.bot.tree.add_command(self._ctx_menu)
        if self._auto_sync_loop is not None and not self._auto_sync_loop.is_running():
            self._auto_sync_loop.start()

    async def cog_unload(self) -> None:
        self.bot.tree.remove_command(
            self._ctx_menu.name, type=discord.AppCommandType.message
        )
        if self._auto_sync_loop is not None and self._auto_sync_loop.is_running():
            self._auto_sync_loop.cancel()
        self.fp.close()

    async def _post_sync_log(self, summary: SyncSummary) -> None:
        if self.log_channel_id is None:
            return
        embed = build_sync_log_embed(summary)
        if embed is None:
            return
        try:
            channel = self.bot.get_channel(self.log_channel_id)
            if channel is None:
                channel = await self.bot.fetch_channel(self.log_channel_id)
            if hasattr(channel, "send"):
                await channel.send(embed=embed)
        except Exception:
            logger.exception(
                "Failed to post sync log embed to channel %s", self.log_channel_id
            )

    async def _run_background_sync(self) -> None:
        await self.bot.wait_until_ready()
        if self._sync_lock.locked():
            return
        async with self._sync_lock:
            try:
                summary = await sync_sheet(
                    db_path=self.db_path, tab="all", show_progress=False
                )
                await self._post_sync_log(summary)
            except Exception:
                logger.exception("Background tracker sync failed")

    @app_commands.command(
        name="identify",
        description="Identify an unreleased or released Yeat song from a clip or URL.",
    )
    @app_commands.describe(
        file="Audio or video clip to identify (up to 50 MB)",
        url="Direct audio URL, pillows.su, imgur.gg, TikTok, X, YouTube, SoundCloud, etc.",
    )
    async def identify_cmd(
        self,
        interaction: discord.Interaction,
        file: discord.Attachment | None = None,
        url: str | None = None,
    ) -> None:
        if file is None and not url:
            await interaction.response.send_message(
                "Provide either an audio/video `file` attachment or a `url`.",
                ephemeral=True,
            )
            return

        if file is not None and file.size > MAX_DOWNLOAD_BYTES:
            await interaction.response.send_message(
                f"Attachment exceeds the {MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB limit.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True)
        try:
            async with self._query_sem:
                if file is not None:
                    data = await file.read()
                    suffix = Path(file.filename).suffix or ".bin"
                    response = await asyncio.to_thread(
                        self.fp.identify_bytes,
                        data,
                        suffix=suffix,
                        max_seconds=MAX_QUERY_SECONDS,
                    )
                else:
                    assert url is not None
                    clean_url = extract_first_url(url) or url.strip()
                    response = await self.fp.identify_url(
                        clean_url, max_seconds=MAX_QUERY_SECONDS
                    )
            await interaction.followup.send(embed=build_identify_embed(response))
        except Exception as exc:
            await interaction.followup.send(
                _fmt_error_msg("Failed to identify audio", exc), ephemeral=True
            )

    @app_commands.command(
        name="stats",
        description="Show indexed track counts and fingerprint database size.",
    )
    async def stats_cmd(self, interaction: discord.Interaction) -> None:
        data = await asyncio.to_thread(self.fp.stats)
        embed = discord.Embed(
            title="Yeat Fingerprinter Stats",
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="Unique Songs",
            value=str(data.get("unique_songs", data["indexed_tracks"])),
            inline=True,
        )
        embed.add_field(
            name="Indexed Clips", value=str(data["indexed_tracks"]), inline=True
        )
        tabs = data.get("by_sheet_tab", {})
        if tabs:
            embed.add_field(
                name="Released / Unreleased",
                value=f"{tabs.get('Released', 0)} / {tabs.get('Unreleased', 0)}",
                inline=True,
            )
        embed.add_field(
            name="Total Landmarks",
            value=f"{data['total_fingerprints']:,}",
            inline=True,
        )
        embed.add_field(
            name="DB Size", value=f"{data['db_size_mb']} MB", inline=True
        )
        embed.add_field(
            name="Failed Tracks", value=str(data["failed_tracks"]), inline=True
        )
        embed.add_field(
            name="Last Sync",
            value=data["sync_meta"].get("last_sync_at", "Never"),
            inline=False,
        )
        await interaction.response.send_message(embed=embed)

    @app_commands.command(
        name="sync",
        description="Incrementally sync Unreleased & Released tracker tracks (Admin only).",
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()  # default_permissions doesn't apply in DMs
    async def sync_cmd(self, interaction: discord.Interaction) -> None:
        if self._sync_lock.locked():
            await interaction.response.send_message(
                "A tracker sync is already in progress. Try again in a moment.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(thinking=True, ephemeral=True)
        async with self._sync_lock:
            try:
                summary = await sync_sheet(
                    db_path=self.db_path, tab="all", show_progress=False
                )
                await self._post_sync_log(summary)
                pruned_txt = (
                    f", **{summary.pruned_stale}** old clips pruned"
                    if summary.pruned_stale > 0
                    else ""
                )
                await interaction.followup.send(
                    f"Sync complete: **{summary.newly_indexed}** newly indexed, "
                    f"**{summary.already_indexed}** already cached{pruned_txt}, "
                    f"**{summary.failed}** failed.",
                    ephemeral=True,
                )
            except Exception as exc:
                await interaction.followup.send(
                    _fmt_error_msg("Sync failed", exc), ephemeral=True
                )

    @app_commands.command(
        name="timeline",
        description="Scan a long clip or IG Live (up to 10 min) and list every song found.",
    )
    @app_commands.describe(
        file="Long audio/video recording to scan (up to 50 MB)",
        url="Direct audio URL, pillows.su, imgur.gg, or social/video URL",
    )
    async def timeline_cmd(
        self,
        interaction: discord.Interaction,
        file: discord.Attachment | None = None,
        url: str | None = None,
    ) -> None:
        if file is None and not url:
            await interaction.response.send_message(
                "Provide either an audio/video `file` attachment or a `url`.",
                ephemeral=True,
            )
            return

        if file is not None and file.size > MAX_DOWNLOAD_BYTES:
            await interaction.response.send_message(
                f"Attachment exceeds the {MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB limit.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True)
        try:
            async with self._query_sem:
                if file is not None:
                    data = await file.read()
                    suffix = Path(file.filename).suffix or ".bin"
                    response = await asyncio.to_thread(
                        self.fp.identify_timeline_bytes,
                        data,
                        suffix=suffix,
                    )
                else:
                    assert url is not None
                    clean_url = extract_first_url(url) or url.strip()
                    response = await self.fp.identify_timeline_url(clean_url)
            await interaction.followup.send(embed=build_timeline_embed(response))
        except Exception as exc:
            await interaction.followup.send(
                _fmt_error_msg("Failed to scan timeline", exc), ephemeral=True
            )

    async def _identify_message_ctx(
        self, interaction: discord.Interaction, message: discord.Message
    ) -> None:
        attachment = next(
            (
                a
                for a in message.attachments
                if (a.content_type or "").startswith(("audio/", "video/"))
                or Path(a.filename).suffix.lower()
                in {
                    ".mp3",
                    ".wav",
                    ".ogg",
                    ".opus",
                    ".m4a",
                    ".flac",
                    ".mp4",
                    ".mov",
                    ".webm",
                }
            ),
            None,
        )
        extracted_url = extract_first_url(message.content or "")
        if extracted_url is None and message.embeds:
            for emb in message.embeds:
                if emb.url:
                    extracted_url = extract_first_url(str(emb.url))
                if extracted_url is None and emb.description:
                    extracted_url = extract_first_url(str(emb.description))
                if extracted_url is not None:
                    break

        if attachment is None and extracted_url is None:
            await interaction.response.send_message(
                "No audio/video attachment or URL found on that message.",
                ephemeral=True,
            )
            return

        if attachment is not None and attachment.size > MAX_DOWNLOAD_BYTES:
            await interaction.response.send_message(
                f"Attachment exceeds the {MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB limit.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True)
        try:
            async with self._query_sem:
                if attachment is not None:
                    data = await attachment.read()
                    suffix = Path(attachment.filename).suffix or ".bin"
                    response = await asyncio.to_thread(
                        self.fp.identify_bytes,
                        data,
                        suffix=suffix,
                        max_seconds=MAX_QUERY_SECONDS,
                    )
                else:
                    assert extracted_url is not None
                    response = await self.fp.identify_url(
                        extracted_url, max_seconds=MAX_QUERY_SECONDS
                    )
            await interaction.followup.send(embed=build_identify_embed(response))
        except Exception as exc:
            await interaction.followup.send(
                _fmt_error_msg("Failed to identify audio", exc), ephemeral=True
            )


class YeatBot(commands.Bot):
    """Standalone Discord bot wrapping YeatIdentifyCog."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        guild_id: int | None = None,
        auto_sync_hours: float | None = None,
        log_channel_id: int | None = None,
    ) -> None:
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)
        self.db_path = get_db_path(db_path)
        self.guild_id = guild_id
        self.auto_sync_hours = auto_sync_hours
        self.log_channel_id = log_channel_id

    async def setup_hook(self) -> None:
        await self.add_cog(
            YeatIdentifyCog(
                self,
                db_path=self.db_path,
                auto_sync_hours=self.auto_sync_hours,
                log_channel_id=self.log_channel_id,
            )
        )
        if self.guild_id is not None:
            guild = discord.Object(id=self.guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()


def run_bot(
    db_path: Path | str | None = None,
    guild_id: int | None = None,
    auto_sync_hours: float | None = None,
    log_channel_id: int | None = None,
) -> None:
    """Load token from environment/.env and launch the Discord bot."""
    load_env()
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            "DISCORD_BOT_TOKEN is not set. Add it to .env or environment variables."
        )
    env_guild = os.environ.get("DISCORD_GUILD_ID", "").strip()
    resolved_guild = (
        guild_id if guild_id is not None else (int(env_guild) if env_guild else None)
    )
    env_log = os.environ.get("DISCORD_LOG_CHANNEL_ID", "").strip()
    resolved_log = (
        log_channel_id
        if log_channel_id is not None
        else (int(env_log) if env_log else None)
    )
    bot = YeatBot(
        db_path=db_path,
        guild_id=resolved_guild,
        auto_sync_hours=auto_sync_hours,
        log_channel_id=resolved_log,
    )
    bot.run(token)
