"""SQL 파일 기반 migration 실행기.

migrations/ 안의 *.sql 파일을 파일명 순으로 적용하고, 적용된 파일명을 schema_migrations
테이블에 기록한다. 이미 적용된 파일은 다시 실행하지 않으므로 여러 번 호출해도 안전하다.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


def connect(db_path: str) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _ensure_migrations_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "filename TEXT PRIMARY KEY, "
        "applied_at TEXT NOT NULL DEFAULT (datetime('now')))"
    )
    conn.commit()


def _applied_migrations(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT filename FROM schema_migrations").fetchall()
    return {row[0] for row in rows}


def run_migrations(conn: sqlite3.Connection, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]:
    """아직 적용되지 않은 migration만 순서대로 적용하고, 적용한 파일명 목록을 반환한다."""
    _ensure_migrations_table(conn)
    already_applied = _applied_migrations(conn)
    newly_applied: list[str] = []
    for path in sorted(migrations_dir.glob("*.sql")):
        if path.name in already_applied:
            continue
        sql = path.read_text(encoding="utf-8")
        # 파일 하나와 적용 기록을 한 트랜잭션으로 묶는다. 중간에 죽어도 반만 적용되지 않는다.
        try:
            conn.executescript("BEGIN IMMEDIATE;\n" + sql)
            conn.execute("INSERT INTO schema_migrations (filename) VALUES (?)", (path.name,))
        except BaseException:
            conn.rollback()
            raise
        conn.commit()
        newly_applied.append(path.name)
    return newly_applied
