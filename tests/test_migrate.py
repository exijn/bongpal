import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bongpal import collector
from bongpal.db import transaction
from bongpal.db.migrate import connect, run_migrations
from bongpal.guild import ChannelInfo


def test_run_migrations_is_idempotent_on_empty_db(tmp_path: Path) -> None:
    db_path = tmp_path / "bongpal.db"
    conn = connect(str(db_path))
    try:
        first = run_migrations(conn)
        assert "0001_init.sql" in first

        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "app_meta" in tables
        assert "schema_migrations" in tables

        second = run_migrations(conn)
        assert second == []
    finally:
        conn.close()


def test_run_migrations_only_applies_new_files(tmp_path: Path) -> None:
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    (migrations_dir / "0001_init.sql").write_text(
        "CREATE TABLE IF NOT EXISTS a (id INTEGER PRIMARY KEY);", encoding="utf-8"
    )

    db_path = tmp_path / "bongpal.db"
    conn = connect(str(db_path))
    try:
        applied = run_migrations(conn, migrations_dir=migrations_dir)
        assert applied == ["0001_init.sql"]

        (migrations_dir / "0002_add_b.sql").write_text(
            "CREATE TABLE IF NOT EXISTS b (id INTEGER PRIMARY KEY);", encoding="utf-8"
        )
        applied_again = run_migrations(conn, migrations_dir=migrations_dir)
        assert applied_again == ["0002_add_b.sql"]
    finally:
        conn.close()


def test_transaction_joins_outer_and_no_bare_connection_context() -> None:
    """`with conn:`은 바깥 트랜잭션까지 커밋한다. 쓰기는 모두 db.transaction을 쓴다."""
    src = Path(__file__).resolve().parent.parent / "src"
    pattern = re.compile(r"^\s*with (?:self\.)?conn(?: as \w+)?:", re.MULTILINE)
    assert [p.name for p in src.rglob("*.py") if pattern.search(p.read_text("utf-8"))] == []


def test_collector_writes_roll_back_with_outer_transaction(tmp_path: Path) -> None:
    conn = connect(str(tmp_path / "nested.db"))
    run_migrations(conn)
    now = datetime(2026, 12, 1, tzinfo=UTC)
    with pytest.raises(RuntimeError), transaction(conn):
        collector.record_ai_call(conn, "2026-12-01")
        collector.add_exclusion(conn, ChannelInfo("c-1", "잡담", "text"), "u-1", now)
        collector.mark_analyzed(conn, ["1"], now)
        assert conn.in_transaction
        raise RuntimeError
    assert collector.ai_calls_on(conn, "2026-12-01") == 0
    assert collector.excluded_ids(conn) == set()
    conn.close()
