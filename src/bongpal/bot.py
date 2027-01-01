"""discord.py 게이트웨이 클라이언트.

연결, 지정 서버(`SERVER`) 외 무시, 이름 해석/공개 범위 점검, 실시간 수정/삭제 반영을 담당한다.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import signal
import sqlite3
from collections.abc import Awaitable, Callable

import discord
from discord import app_commands

from bongpal import collector, discord_commands, health
from bongpal.cards import Posted
from bongpal.config import Settings
from bongpal.discord_api import DiscordRest
from bongpal.guild import ResolutionResult, build_resolution, channel_from_json
from bongpal.timeutil import utcnow
from bongpal.ui import Reply

logger = logging.getLogger("bongpal.bot")


def build_intents(members: bool = True) -> discord.Intents:
    intents = discord.Intents.default()
    intents.message_content = True
    intents.members = members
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
    def __init__(
        self, settings: Settings, conn: sqlite3.Connection, members_intent: bool = True
    ) -> None:
        super().__init__(
            intents=build_intents(members_intent),
            allowed_mentions=discord.AllowedMentions.none(),
            # 구성원은 실행할 때마다 REST로 읽어 필요한 것만 DB에 둔다. 메모리에 쌓지 않는다.
            chunk_guilds_at_startup=False,
            member_cache_flags=discord.MemberCacheFlags.none(),
        )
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
        # 누른 일정의 카드를 고치는 함수. main이 Board에 연결한다.
        self.card_handler: Callable[[set[int]], asyncio.Task | None] | None = None
        # Discord 연결 후 한 번 부르는 함수(스케줄러 시작 등).
        self.on_first_ready: Callable[[], Awaitable[None]] | None = None
        # 종료할 때 부르는 함수(스케줄러 정지).
        self.on_shutdown: Callable[[], None] | None = None
        self._background: set[asyncio.Task] = set()
        self._closing: asyncio.Task | None = None

    def track(self, task: asyncio.Task) -> None:
        """백그라운드 작업을 잡아 둔다(가비지 수집 방지, 종료 시 취소)."""
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def close(self) -> None:
        """SIGTERM(docker stop) 등으로 종료할 때: 새 정기 실행을 막고 진행 중 작업을 취소한다.

        DB 변경은 모두 트랜잭션 단위라 중간에 끊겨도 깨지지 않는다. 끊긴 실행은 다음 시작 때
        INTERRUPTED로 정리되고 이어서 돈다.
        """
        if self.on_shutdown is not None:
            self.on_shutdown()
        for task in list(self._background):
            task.cancel()
        await super().close()

    @property
    def rest(self) -> DiscordRest:
        return DiscordRest(self.http)

    async def setup_hook(self) -> None:
        health.clear()
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        if os.name == "posix":
            # docker stop은 SIGTERM을 보낸다. discord.py의 run()은 SIGINT만 처리하므로 직접 받는다.
            loop = asyncio.get_running_loop()
            loop.add_signal_handler(signal.SIGTERM, self._on_sigterm)

    def _on_sigterm(self) -> None:
        logger.info("SIGTERM 받음, 정상 종료합니다")
        health.clear()
        # close()는 백그라운드 작업을 취소하므로 종료 작업은 따로 잡아 둔다.
        self._closing = asyncio.create_task(self.close())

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
        await discord_commands.handle_interaction(self, interaction)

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


class DiscordPort:
    """파이프라인이 쓰는 Discord 기능 묶음."""

    def __init__(self, client: BongpalClient) -> None:
        self.client = client

    async def resolve(self) -> ResolutionResult:
        return await self.client.refresh_resolution()

    @property
    def rest(self) -> DiscordRest:
        return self.client.rest

    @property
    def bot_user_id(self) -> str:
        assert self.client.user is not None
        return str(self.client.user.id)

    async def _channel(self, channel_id: str):
        channel = self.client.get_channel(int(channel_id))
        if channel is None:
            channel = await self.client.fetch_channel(int(channel_id))
        return channel

    async def send(self, channel_id: str, message: Reply) -> str:
        channel = await self._channel(channel_id)
        sent = await channel.send(**discord_commands.message_kwargs(message))
        return str(sent.id)

    async def edit(self, channel_id: str, message_id: str, message: Reply) -> bool:
        """그 자리에서 고친다. 메시지가 지워졌으면 False."""
        channel = await self._channel(channel_id)
        kwargs = discord_commands.message_kwargs(message)
        kwargs = {"content": None, "embeds": [], "view": None, **kwargs}
        try:
            await channel.get_partial_message(int(message_id)).edit(**kwargs)
        except discord.NotFound:
            return False
        return True

    async def delete(self, channel_id: str, message_id: str) -> None:
        channel = await self._channel(channel_id)
        try:
            await channel.get_partial_message(int(message_id)).delete()
        except discord.NotFound:
            pass

    async def own_messages(self, channel_id: str) -> list[Posted]:
        """출력 채널에 있는 봇 자신의 메시지 전부."""
        channel = await self._channel(channel_id)
        me = self.bot_user_id
        return [
            Posted(
                str(m.id),
                m.content,
                [e.footer.text for e in m.embeds if e.footer.text],
                [
                    c.custom_id
                    for row in m.components
                    for c in getattr(row, "children", [])
                    if getattr(c, "custom_id", None)
                ],
            )
            async for m in channel.history(limit=None)
            if str(m.author.id) == me
        ]
