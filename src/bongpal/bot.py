"""discord.py 게이트웨이 클라이언트.

연결, 지정 서버(`SERVER`) 외 무시, 이름 해석/공개 범위 점검 실행을 담당한다.
실제 메시지 수집(T3)과 명령어(T8)는 이 클라이언트에 이어 붙인다.
"""

from __future__ import annotations

import asyncio
import logging
import math

import discord

from bongpal import health
from bongpal.config import Settings
from bongpal.discord_api import DiscordRest
from bongpal.guild import (
    ResolutionResult,
    build_resolution,
    channel_from_json,
    match_exclusion_names,
)

logger = logging.getLogger("bongpal.bot")


def build_intents() -> discord.Intents:
    intents = discord.Intents.default()
    intents.message_content = True
    intents.members = False
    intents.presences = False
    return intents


class BongpalClient(discord.Client):
    def __init__(self, settings: Settings) -> None:
        super().__init__(intents=build_intents())
        self.settings = settings
        self.resolution: ResolutionResult | None = None
        self._heartbeat_task: asyncio.Task | None = None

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

    def is_target_guild(self, guild_id: int) -> bool:
        return self.resolution is not None and str(guild_id) == self.resolution.guild_id

    async def refresh_resolution(self, guild_id: str) -> ResolutionResult:
        """이름 해석과 공개 범위를 다시 계산한다. 시작 시, 그리고 매 정기 실행 직전에 부른다."""
        rest = DiscordRest(self.http)
        raw_roles = await rest.guild_roles(guild_id)
        raw_channels = await rest.guild_channels(guild_id)
        matched, missing = match_exclusion_names(
            self.settings.excluded_channel_names, [channel_from_json(c) for c in raw_channels]
        )
        result = build_resolution(
            guild_id=guild_id,
            raw_roles=raw_roles,
            raw_channels=raw_channels,
            member_role_name=self.settings.member_role,
            admin_role_names=self.settings.admin_role_names,
            output_channel_name=self.settings.output_channel,
            excluded_ids={c.id for c in matched},
        )
        result.problems.extend(f"EXCLUDED_CHANNELS 항목 '{n}' 매칭 채널 없음" for n in missing)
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
        other_guild_names = [g.name for g in self.guilds if g.id != guild.id]
        if other_guild_names:
            logger.warning("지정되지 않은 서버는 무시합니다: %s", ", ".join(other_guild_names))

        await self.refresh_resolution(str(guild.id))
        logger.info("박봉팔 Discord 연결 완료")

    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or not self.is_target_guild(message.guild.id):
            return
        # 메시지 수집은 T3에서 구현한다.
