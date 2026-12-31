"""박봉팔 엔트리포인트.

설정 로딩과 migration을 먼저 수행한 뒤 Discord 클라이언트를 구동한다.
discord.py의 `Client.run()`이 SIGINT/SIGTERM을 받아 정상 종료하는 것까지 담당한다.
"""

from __future__ import annotations

import logging
import sys

import discord

from bongpal.bot import BongpalClient
from bongpal.config import load_settings
from bongpal.db.migrate import connect, run_migrations

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("bongpal")


def main() -> None:
    settings = load_settings()

    conn = connect(settings.db_path)
    try:
        applied = run_migrations(conn)
        if applied:
            logger.info("migration 적용: count=%d", len(applied))
        else:
            logger.info("migration 적용할 항목 없음")
    finally:
        conn.close()

    client = BongpalClient(settings=settings)
    try:
        client.run(settings.discord_bot_token, log_handler=None)
    except discord.LoginFailure:
        logger.error("Discord 로그인 실패: DISCORD_BOT_TOKEN을 확인하세요")
        sys.exit(1)


if __name__ == "__main__":
    main()
