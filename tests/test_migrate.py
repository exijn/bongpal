import json
import re
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bongpal import collector, items
from bongpal.db import transaction
from bongpal.db.migrate import MIGRATIONS_DIR, connect, run_migrations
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


def _old_db(tmp_path: Path):
    """업무와 일정이 나뉘어 있던 때의 DB."""
    old = tmp_path / "old"
    old.mkdir()
    for f in sorted(MIGRATIONS_DIR.glob("*.sql"))[:4]:
        shutil.copy(f, old)
    conn = connect(str(tmp_path / "old.db"))
    run_migrations(conn, old)
    conn.executescript("""
    INSERT INTO sources (id, top_channel_id, kind, name, state, updated_at)
        VALUES ('pub', 'pub', 'text', '잡담', 'ACTIVE', 'x');
    INSERT INTO messages (id, source_id, top_channel_id, author_id, author_name, content,
        created_at, analyzed_at) VALUES ('7', 'pub', 'pub', 'u', 'n', '본문', 'x', 'x');
    INSERT INTO tasks (id, title, description, status, due_date, origin, created_by, manual_fields,
        version, dedupe_key, created_at, updated_at) VALUES
        (3, '대기', '설명', 'PENDING', '2026-12-05', 'AI', 'ai', '["due_date"]', 2, 'k3', 'c', 'u'),
        (4, '진행', '', 'IN_PROGRESS', NULL, 'AI', 'ai', '[]', 1, NULL, 'c', 'u'),
        (5, '막힘', '', 'BLOCKED', NULL, 'MANUAL', 'u1', '["assignees"]', 1, NULL, 'c', 'u'),
        (6, '완료', '', 'COMPLETED', NULL, 'AI', 'ai', '[]', 1, NULL, 'c', 'u'),
        (7, '취소', '', 'CANCELLED', NULL, 'AI', 'ai', '[]', 2, NULL, 'c', 'u');
    INSERT INTO task_assignees VALUES (4, 'u1', '가나다');
    INSERT INTO events (id, title, status, start_date, start_time, origin, created_by,
        manual_fields, version, dedupe_key, created_at, updated_at) VALUES
        (1, '총회', 'SCHEDULED', '2026-12-10', '18:00', 'AI', 'ai', '["start_time"]', 2, 'e1',
         'c', 'u'),
        (2, '취소된 행사', 'CANCELLED', '2026-12-11', NULL, 'AI', 'ai', '[]', 2, NULL, 'c', 'u');
    INSERT INTO item_sources VALUES ('task', 3, '7'), ('event', 1, '7');
    INSERT INTO change_log (id, item_type, item_id, action, field, old_value, new_value,
        actor_type, actor_id, at) VALUES
        (1, 'task', 9, 'create', NULL, NULL, '{}', 'ai', 'ai', 't'),
        (2, 'task', 3, 'update', 'due_date', NULL, '2026-12-05', 'user', 'u1', 't'),
        (3, 'task', 5, 'update', 'status', 'PENDING', 'BLOCKED', 'user', 'u1', 't'),
        (4, 'task', 7, 'update', 'status', 'PENDING', 'CANCELLED', 'user', 'u1', 't'),
        (5, 'event', 1, 'update', 'start_time', NULL, '18:00', 'user', 'u1', 't');
    INSERT INTO proposals (id, item_type, kind, target_id, target_version, proposed, reason,
        dedupe_key, created_at) VALUES
        (1, 'task', 'create', NULL, NULL,
         '{"title":"새 일","description":"d","due_date":null,"assignees":[["u1","가나다"]]}',
         'r', 'p1', 't'),
        (2, 'event', 'update', 1, 2, '{"start_date":"2026-12-12","start_time":"19:00"}', '', 'p2',
         't'),
        (3, 'task', 'update', 3, 1, '{"status":"COMPLETED"}', '', 'p3', 't'),
        (4, 'event', 'update', 1, 2, '{"status":"CANCELLED"}', '', 'p4', 't');
    INSERT INTO proposal_sources VALUES (1, '7');
    INSERT INTO analysis_results (run_key, message_ids, members, today, raw, applied, created_at)
        VALUES ('r', '["7"]', '{}', 'd', 'x', 0, 't'), ('r', '[]', '{}', 'd', NULL, 1, 't');
    """)
    return conn


def test_tasks_and_events_become_items(tmp_path: Path) -> None:
    conn = _old_db(tmp_path)
    try:
        assert run_migrations(conn) == ["0005_items.sql"] and run_migrations(conn) == []
        shift = 9  # 이미 지워진 업무까지 포함해 가장 큰 업무 번호
        rows = {
            r["id"]: (r["title"], r["status"], r["date"], r["time"], r["hidden"])
            for r in conn.execute("SELECT * FROM items")
        }
        assert rows == {
            3: ("대기", "TODO", "2026-12-05", None, None),
            4: ("진행", "DOING", None, None, None),
            5: ("막힘", "DOING", None, None, None),
            6: ("완료", "DONE", None, None, None),
            7: ("취소", "TODO", None, None, "CANCELLED"),
            shift + 1: ("총회", "TODO", "2026-12-10", "18:00", None),
            shift + 2: ("취소된 행사", "TODO", "2026-12-11", None, "CANCELLED"),
        }
        assert items.get(conn, 3).manual_fields == ["date"]
        assert items.get(conn, shift + 1).manual_fields == ["time"]
        assert items.get(conn, 4).assignees == [("u1", "가나다")]
        assert items.get(conn, 3).source_message_ids == ["7"]
        assert items.get(conn, shift + 1).source_message_ids == ["7"]
        assert conn.execute("SELECT description FROM items WHERE id = 3").fetchone()[0] == "설명"
        log = [tuple(r)[:6] for r in conn.execute("SELECT * FROM change_log ORDER BY id")]
        assert log == [
            (1, 9, "create", None, None, "{}"),
            (2, 3, "update", "date", None, "2026-12-05"),
            (3, 5, "update", "status", "TODO", "DOING"),
            (4, 7, "update", "hidden", None, "CANCELLED"),
            (5, shift + 1, "update", "time", None, "18:00"),
        ]
        proposals = {p.id: p for p in items.pending_proposals(conn)}
        assert proposals[1].proposed == {
            "title": "새 일",
            "date": None,
            "assignees": [["u1", "가나다"]],
        }
        assert proposals[1].source_message_ids == ["7"]
        assert proposals[2].proposed == {"date": "2026-12-12", "time": "19:00"}
        assert (proposals[2].target_id, proposals[2].base_log_id) == (shift + 1, 5)
        assert (proposals[3].proposed, proposals[3].base_log_id) == ({"status": "DONE"}, 0)
        assert proposals[4].proposed == {"hidden": "CANCELLED"}
        assert conn.execute("SELECT COUNT(*) FROM analysis_results").fetchone()[0] == 1
        # 담당자를 채울 일정: 열려 있고, 근거가 있고, 담당자가 없고, 사람이 정하지 않은 것
        fill = conn.execute("SELECT value FROM app_meta WHERE key = 'fill_pending'").fetchone()[0]
        assert json.loads(fill) == [3, shift + 1]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        assert not tables & {"tasks", "events", "task_assignees"}
    finally:
        conn.close()


def test_failed_migration_leaves_database_untouched(tmp_path: Path) -> None:
    conn = _old_db(tmp_path)
    broken = tmp_path / "broken"
    shutil.copytree(MIGRATIONS_DIR, broken)
    sql = (broken / "0005_items.sql").read_text("utf-8")
    (broken / "0005_items.sql").write_text(sql + "\nSELECT * FROM missing;", encoding="utf-8")
    with pytest.raises(sqlite3.Error):
        run_migrations(conn, broken)
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 5
    assert run_migrations(conn) == ["0005_items.sql"]  # 고친 뒤 다시 적용된다
    conn.close()
