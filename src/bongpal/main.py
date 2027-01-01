"""박봉팔 엔트리포인트.

설정 로딩과 migration을 먼저 수행한 뒤 Discord 클라이언트를 구동한다.
discord.py의 `Client.run()`이 SIGINT/SIGTERM을 받아 정상 종료하는 것까지 담당한다.
"""

from __future__ import annotations

import asyncio
import logging
import sys

import discord

from bongpal.ai.provider import create_provider
from bongpal.bot import BongpalClient, DiscordPort
from bongpal.config import load_settings
from bongpal.db.migrate import connect, run_migrations
from bongpal.pipeline import Pipeline
from bongpal.scheduler import Scheduler

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("bongpal")


def run(settings, conn, provider, *, members_intent: bool) -> None:
    """Discord에 연결해 끝날 때까지 돈다."""
    client = BongpalClient(settings=settings, conn=conn, members_intent=members_intent)
    pipeline = Pipeline(conn, settings, provider, DiscordPort(client))
    scheduler = Scheduler(pipeline, settings)
    client.sync_handler = pipeline.sync_reply
    client.card_handler = pipeline.board.request

    async def first_ready() -> None:
        scheduler.start()
        client.track(asyncio.create_task(scheduler.startup()))

    client.on_first_ready = first_ready
    client.on_shutdown = scheduler.shutdown
    try:
        client.run(settings.discord_bot_token.get_secret_value(), log_handler=None)
    finally:
        scheduler.shutdown()


def main() -> None:
    settings = load_settings()
    try:
        provider = create_provider(settings)
    except ValueError as exc:
        logger.error("%s", exc)
        sys.exit(1)

    conn = connect(settings.db_path)
    applied = run_migrations(conn)
    if applied:
        logger.info("migration 적용: count=%d", len(applied))
    else:
        logger.info("migration 적용할 항목 없음")
    logger.info("AI Provider: %s", provider.name)
    try:
        try:
            run(settings, conn, provider, members_intent=True)
        except discord.PrivilegedIntentsRequired:
            logger.error(
                "Discord가 연결을 거부했습니다. 개발자 포털에서 봇의 Server Members Intent와"
                " Message Content Intent를 켜세요. Server Members Intent 없이 다시 연결합니다"
            )
            run(settings, conn, provider, members_intent=False)
    except discord.LoginFailure:
        logger.error("Discord 로그인 실패: DISCORD_BOT_TOKEN을 확인하세요")
        sys.exit(1)
    except discord.PrivilegedIntentsRequired:
        logger.error("Discord 개발자 포털에서 봇의 Message Content Intent를 켜세요")
        sys.exit(1)
    finally:
        conn.close()
        logger.info("박봉팔 종료")


if __name__ == "__main__":
    main()
