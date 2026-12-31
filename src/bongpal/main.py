"""박봉팔 엔트리포인트.

T1 단계에서는 설정 로딩과 migration만 수행하고 종료 신호를 기다린다.
Discord 연결과 스케줄러는 T2 이후에 이 자리에 이어 붙인다.
"""

from __future__ import annotations

import logging
import signal
import threading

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

    logger.info("박봉팔 시작 준비 완료")

    stop_event = threading.Event()

    def _handle_stop(signum: int, _frame: object) -> None:
        logger.info("종료 신호 수신 signal=%d", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    stop_event.wait()
    logger.info("박봉팔 종료")


if __name__ == "__main__":
    main()
