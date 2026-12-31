import shutil
import sqlite3
from pathlib import Path

import pytest

from bongpal import dbtool, health


def _rows(db: Path) -> list[int]:
    conn = sqlite3.connect(db)
    try:
        return [r[0] for r in conn.execute("SELECT v FROM t ORDER BY v")]
    finally:
        conn.close()


def _make_wal_db(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE t (v INTEGER)")
    conn.execute("INSERT INTO t VALUES (1)")
    conn.commit()
    return conn


def test_backup_of_live_wal_db_contains_committed_rows(tmp_path: Path) -> None:
    db = tmp_path / "bongpal.db"
    conn = _make_wal_db(db)
    try:
        conn.execute("INSERT INTO t VALUES (2)")
        conn.commit()  # 아직 WAL에만 있다
        dest = dbtool.backup(db, tmp_path / "backups" / "b.db")
    finally:
        conn.close()
    assert _rows(dest) == [1, 2]
    assert not Path(str(dest) + "-wal").exists()
    assert dbtool.integrity_ok(dest)


def test_restore_ignores_leftover_wal_files(tmp_path: Path) -> None:
    db = tmp_path / "bongpal.db"
    conn = _make_wal_db(db)
    backup_file = dbtool.backup(db, tmp_path / "b.db")  # [1]

    # 백업 뒤에 생긴 변경이 WAL에 남은 채로 프로세스가 죽은 상황을 만든다.
    conn.execute("INSERT INTO t VALUES (99)")
    conn.commit()
    stale_wal = tmp_path / "stale-wal"
    shutil.copyfile(Path(str(db) + "-wal"), stale_wal)
    conn.close()
    shutil.copyfile(stale_wal, Path(str(db) + "-wal"))
    Path(str(db) + "-shm").write_bytes(b"\0" * 32768)

    dbtool.restore(backup_file, db)

    assert not Path(str(db) + "-wal").exists()
    assert not Path(str(db) + "-shm").exists()
    assert _rows(db) == [1]


def test_restore_refuses_corrupt_backup_and_keeps_db(tmp_path: Path) -> None:
    db = tmp_path / "bongpal.db"
    _make_wal_db(db).close()
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not a database" * 100)

    with pytest.raises(dbtool.DbToolError):
        dbtool.restore(bad, db)
    with pytest.raises(dbtool.DbToolError):
        dbtool.restore(tmp_path / "missing.db", db)
    assert _rows(db) == [1]


def test_dbtool_cli_exit_codes(tmp_path: Path) -> None:
    db = tmp_path / "bongpal.db"
    _make_wal_db(db).close()
    assert dbtool.main(["backup", str(db), str(tmp_path / "x.db")]) == 0
    assert dbtool.main(["check", str(tmp_path / "x.db")]) == 0
    assert dbtool.main(["check", str(tmp_path / "nope.db")]) == 1
    assert dbtool.main(["restore", str(tmp_path / "nope.db"), str(db)]) == 1
    assert dbtool.main(["bogus"]) == 2


def test_heartbeat_freshness(tmp_path: Path) -> None:
    path = tmp_path / "hb"
    assert not health.is_healthy(path)
    health.beat(path, now=1000.0)
    assert health.is_healthy(path, now=1030.0)
    assert not health.is_healthy(path, now=1000.0 + health.MAX_AGE_SECONDS + 1)
    health.clear(path)
    assert not health.is_healthy(path, now=1000.0)
