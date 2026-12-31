"""컨테이너 헬스체크.

봇은 Discord 게이트웨이에 연결돼 있는 동안 주기적으로 heartbeat 파일을 갱신한다. Docker
HEALTHCHECK가 `python -m bongpal.health`로 이 파일이 충분히 최근인지 확인한다. 프로세스가 죽거나
연결이 끊긴 채로 멈추면 파일이 낡아서 unhealthy가 된다.

heartbeat 파일은 볼륨이 아니라 컨테이너의 /tmp에 둔다. 시작할 때 지우므로 재시작 전의 값이
남아 healthy로 보이는 일이 없다.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

HEARTBEAT_PATH = Path(os.environ.get("BONGPAL_HEARTBEAT", "/tmp/bongpal-heartbeat"))
HEARTBEAT_INTERVAL_SECONDS = 20
MAX_AGE_SECONDS = 90


def clear(path: Path = HEARTBEAT_PATH) -> None:
    path.unlink(missing_ok=True)


def beat(path: Path = HEARTBEAT_PATH, now: float | None = None) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(str(now if now is not None else time.time()), encoding="utf-8")
    os.replace(tmp, path)


def is_healthy(
    path: Path = HEARTBEAT_PATH, now: float | None = None, max_age: float = MAX_AGE_SECONDS
) -> bool:
    try:
        ts = float(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    current = now if now is not None else time.time()
    return 0 <= current - ts <= max_age


def main() -> None:
    sys.exit(0 if is_healthy() else 1)


if __name__ == "__main__":
    main()
