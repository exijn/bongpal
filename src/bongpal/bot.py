"""discord.py 게이트웨이 클라이언트.

연결, 지정 서버(`SERVER`) 외 무시, 이름 해석/공개 범위 점검, 실시간 수정/삭제 반영을 담당한다.
"""

from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
from collections.abc import Awaitable, Callable

import discord
from discord import app_commands

from bongpal import collector, discord_commands, health
from bongpal.commands import Reply
from bongpal.config import Settings
from bongpal.discord_api import DiscordRest
from bongpal.guild import ResolutionResult, build_resolution, channel_from_json
from bongpal.timeutil import utcnow

logger = logging.getLogger("bongpal.bot")


def build_intents() -> discord.Intents:
    intents = discord.Intents.default()
    intents.message_content = True
    intents.members = False
    intents.presences = False
    return intents


async def resolve(
    rest: DiscordRest, conn: sqlite3.Connection, settings: Settings, guild_id: str
) -> ResolutionResult:
    """이름 해석과 공개 범위를 계산한다. 최초 1회는 `.env`의 제외 목록을 DB에 seed한다."""
    raw_roles = await rest.guild_roles(guild_id)
    raw_channels = await rest.guild_channels(guild_id)
    missing = collector.seed_exclusions(
        conn,
        settings.excluded_channel_names,
        [channel_from_json(c) for c in raw_channels],
        utcnow(),
    )
    result = build_resolution(
        guild_id=guild_id,
        raw_roles=raw_roles,
        raw_channels=raw_channels,
        member_role_name=settings.member_role,
        admin_role_names=settings.admin_role_names,
        output_channel_name=settings.output_channel,
        excluded_ids=collector.excluded_ids(conn),
    )
    result.problems.extend(f"EXCLUDED_CHANNELS 항목 '{n}' 매칭 채널 없음" for n in missing)
    return result


class BongpalClient(discord.Client):
    def __init__(self, settings: Settings, conn: sqlite3.Connection) -> None:
        super().__init__(intents=build_intents(), allowed_mentions=discord.AllowedMentions.none())
        self.settings = settings
        self.conn = conn
        self.guild_id: str | None = None
        self.resolution: ResolutionResult | None = None
        self._heartbeat_task: asyncio.Task | None = None
        self.tree = app_commands.CommandTree(self)
        discord_commands.register(self, self.tree)
        self._commands_synced = False
        # /sync가 부르는 함수. 스케줄러(T10)가 연결한다.
        self.sync_handler: Callable[[], Awaitable[Reply]] | None = None
        # Discord 연결 후 한 번 부르는 함수(스케줄러 시작 등).
        self.on_first_ready: Callable[[], Awaitable[None]] | None = None

    @property
    def rest(self) -> DiscordRest:
        return DiscordRest(self.http)

    async def setup_hook(self) -> None:
        health.clear()
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

    async def _heartbeat_loop(self) -> None:
        """게이트웨이에 연결돼 있을 때만 heartbeat를 남긴다(헬스체크가 이 파일을 본다)."""
        while not self.is_closed():
            if self.is_ready() and math.isfinite(self.latency):
                try:
                    health.beat()
                except OSError:
                    logger.warning("heartbeat 기록 실패")
            await asyncio.sleep(health.HEARTBEAT_INTERVAL_SECONDS)

    def is_target_guild(self, guild_id: int | None) -> bool:
        return guild_id is not None and self.guild_id is not None and str(guild_id) == self.guild_id

    async def refresh_resolution(self) -> ResolutionResult:
        """시작 시, 그리고 매 실행 직전에 부른다."""
        assert self.guild_id is not None
        result = await resolve(self.rest, self.conn, self.settings, self.guild_id)
        self.resolution = result
        if result.problems:
            for problem in result.problems:
                logger.error("설정 해석 실패: %s", problem)
        else:
            logger.info(
                "설정 해석 완료: 수집 대상 %d개, 제외 %d개",
                len(result.collected_channel_ids),
                len(result.skipped),
            )
        return result

    async def on_ready(self) -> None:
        target_name = self.settings.server.strip().lower()
        matches = [g for g in self.guilds if g.name.strip().lower() == target_name]
        if len(matches) != 1:
            logger.error(
                "서버 이름 '%s' 해석 실패: 봇이 속한 길드 중 일치 %d개",
                self.settings.server,
                len(matches),
            )
            await self.close()
            return

        guild = matches[0]
        if self.guild_id is None:
            self.guild_id = str(guild.id)
            others = [g.name for g in self.guilds if g.id != guild.id]
            if others:
                logger.warning("지정되지 않은 서버는 무시합니다: %s", ", ".join(others))
            await self.refresh_resolution()
        if not self._commands_synced:
            target = discord.Object(id=int(self.guild_id))
            self.tree.copy_global_to(guild=target)
            await self.tree.sync(guild=target)
            self._commands_synced = True
            if self.on_first_ready is not None:
                await self.on_first_ready()
        logger.info("박봉팔 Discord 연결 완료")

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        if not self.is_target_guild(interaction.guild_id):
            return
        await discord_commands.handle_component(self, interaction)

    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        if not self.is_target_guild(payload.guild_id):
            return
        content = payload.data.get("content")
        collector.apply_realtime_edit(self.conn, str(payload.message_id), content, utcnow())

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        if not self.is_target_guild(payload.guild_id):
            return
        collector.apply_realtime_delete(self.conn, [str(payload.message_id)], utcnow())

    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        if not self.is_target_guild(payload.guild_id):
            return
        ids = [str(i) for i in payload.message_ids]
        collector.apply_realtime_delete(self.conn, ids, utcnow())

    async def collect_once(self) -> collector.CollectStats:
        result = await self.refresh_resolution()
        assert self.user is not None
        return await collector.collect(
            self.conn,
            self.rest,
            result,
            bot_user_id=str(self.user.id),
            now=utcnow(),
            backfill_days=self.settings.initial_backfill_days,
            rescan_days=self.settings.rescan_days,
            retention_days=self.settings.message_retention_days,
        )
