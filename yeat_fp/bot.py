"""Discord bot providing /identify, right-click Identify Song, /stats, and /sync."""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from .api import IdentifyResponse, YeatFingerprinter
from .config import MAX_DOWNLOAD_BYTES, MAX_QUERY_SECONDS, get_db_path, load_env
from .sync import sync_sheet

_URL_RE = re.compile(r"https?://[^\s<>]+")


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
            name="Timestamp", value=_fmt_mmss(best.match_time_sec), inline=True
        )
        embed.add_field(
            name="Accuracy",
            value=f"{_fmt_pct(best.accuracy_pct)} ({best.confidence.title()})",
            inline=True,
        )
        embed.add_field(
            name="Availability",
            value=f"{best.available_length or '-'} · {best.quality or '-'}",
            inline=True,
        )
        embed.add_field(
            name="Track Length", value=best.track_length or "Unknown", inline=True
        )
        leak_info = best.leak_date or "-"
        if best.og_file_leak_date and best.og_file_leak_date != "N/A":
            leak_info = f"{leak_info} (OG: {best.og_file_leak_date})"
        embed.add_field(name="Leak Date", value=_truncate(leak_info, 256), inline=True)

        link_parts: list[str] = []
        if best.primary_url:
            link_parts.append(f"[Audio]({best.primary_url})")
        if best.sheet_url:
            row_label = f"Row #{best.sheet_row}" if best.sheet_row else "Row"
            link_parts.append(f"[Sheet {row_label}]({best.sheet_url})")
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
                f"• [{_truncate(c.name, 60)}]({c.primary_url}) ({c.era or '?'}, {_fmt_pct(c.accuracy_pct)})"
                if c.primary_url
                else f"• {_truncate(c.name, 60)} ({c.era or '?'}, {_fmt_pct(c.accuracy_pct)})"
                for c in close_others
            ]
            embed.add_field(
                name="Other Close Versions",
                value=_truncate("\n".join(lines), 1000),
                inline=False,
            )

        embed.set_footer(
            text=f"Query {response.query_duration_sec:.1f}s · {response.elapsed_ms:.0f} ms"
        )
        return embed

    embed = discord.Embed(
        title="No Confident Match Found",
        description=(
            "Could not confidently match this clip to an indexed Yeat Unreleased track."
        ),
        color=discord.Color.orange(),
    )
    if response.candidates:
        lines = [
            f"• {_truncate(c.name, 60)} ({c.era or '?'}, {_fmt_pct(c.accuracy_pct)})"
            for c in response.candidates[:3]
        ]
        embed.add_field(
            name="Closest Candidates (Low Confidence)",
            value=_truncate("\n".join(lines), 1000),
            inline=False,
        )
    embed.set_footer(
        text=f"Query {response.query_duration_sec:.1f}s · {response.elapsed_ms:.0f} ms"
    )
    return embed


class YeatBot(commands.Bot):
    """Discord bot exposing Yeat unreleased song identification commands."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        guild_id: int | None = None,
    ) -> None:
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)
        self.db_path = get_db_path(db_path)
        self.guild_id = guild_id
        self.fp = YeatFingerprinter(self.db_path)
        self._register_commands()

    def _register_commands(self) -> None:
        @self.tree.command(
            name="identify",
            description="Identify an unreleased Yeat song from an uploaded clip or URL.",
        )
        @app_commands.describe(
            file="Audio or video clip to identify (up to 50 MB)",
            url="Direct audio URL, pillows.su link, or imgur.gg link",
        )
        async def identify_cmd(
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
                    response = await self.fp.identify_url(
                        url.strip(), max_seconds=MAX_QUERY_SECONDS
                    )
                await interaction.followup.send(embed=build_identify_embed(response))
            except Exception as exc:
                await interaction.followup.send(
                    f"Failed to identify audio: `{exc}`", ephemeral=True
                )

        @self.tree.command(
            name="stats",
            description="Show indexed track counts and fingerprint database size.",
        )
        async def stats_cmd(interaction: discord.Interaction) -> None:
            data = self.fp.stats()
            embed = discord.Embed(
                title="Yeat Unreleased Fingerprinter Stats",
                color=discord.Color.blurple(),
            )
            embed.add_field(
                name="Indexed Tracks", value=str(data["indexed_tracks"]), inline=True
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

        @self.tree.command(
            name="sync",
            description="Incrementally sync new Unreleased sheet tracks (Admin only).",
        )
        @app_commands.default_permissions(administrator=True)
        async def sync_cmd(interaction: discord.Interaction) -> None:
            await interaction.response.defer(thinking=True, ephemeral=True)
            try:
                summary = await sync_sheet(db_path=self.db_path, show_progress=False)
                await interaction.followup.send(
                    f"Sync complete: **{summary.newly_indexed}** newly indexed, "
                    f"**{summary.already_indexed}** already cached, "
                    f"**{summary.failed}** failed.",
                    ephemeral=True,
                )
            except Exception as exc:
                await interaction.followup.send(
                    f"Sync failed: `{exc}`", ephemeral=True
                )

        @self.tree.context_menu(name="Identify Song")
        async def identify_message_ctx(
            interaction: discord.Interaction, message: discord.Message
        ) -> None:
            attachment = next(
                (
                    a
                    for a in message.attachments
                    if (a.content_type or "").startswith(("audio/", "video/"))
                    or Path(a.filename).suffix.lower()
                    in {".mp3", ".wav", ".ogg", ".opus", ".m4a", ".flac", ".mp4", ".mov", ".webm"}
                ),
                None,
            )
            url_match = _URL_RE.search(message.content or "")

            if attachment is None and url_match is None:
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
                    assert url_match is not None
                    response = await self.fp.identify_url(
                        url_match.group(0), max_seconds=MAX_QUERY_SECONDS
                    )
                await interaction.followup.send(embed=build_identify_embed(response))
            except Exception as exc:
                await interaction.followup.send(
                    f"Failed to identify audio: `{exc}`", ephemeral=True
                )

    async def setup_hook(self) -> None:
        if self.guild_id is not None:
            guild = discord.Object(id=self.guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()

    async def close(self) -> None:
        self.fp.close()
        await super().close()


def run_bot(
    db_path: Path | str | None = None, guild_id: int | None = None
) -> None:
    """Load token from environment/.env and launch the Discord bot."""
    load_env()
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            "DISCORD_BOT_TOKEN is not set. Add it to .env or environment variables."
        )
    env_guild = os.environ.get("DISCORD_GUILD_ID", "").strip()
    resolved_guild = guild_id if guild_id is not None else (int(env_guild) if env_guild else None)
    bot = YeatBot(db_path=db_path, guild_id=resolved_guild)
    bot.run(token)
