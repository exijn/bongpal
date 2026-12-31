from datetime import UTC, datetime
from pathlib import Path

import pytest

from bongpal.db.migrate import connect, run_migrations

NOW = datetime(2026, 12, 1, 3, 0, tzinfo=UTC)  # 가상의 기준 시각 (KST 12:00)


@pytest.fixture
def db(tmp_path: Path):
    conn = connect(str(tmp_path / "bongpal.db"))
    run_migrations(conn)
    yield conn
    conn.close()


@pytest.fixture
def now() -> datetime:
    return NOW
