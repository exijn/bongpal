from pathlib import Path

from bongpal.db.migrate import connect, run_migrations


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
