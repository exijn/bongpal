"""SQLite 온라인 백업과 안전한 복구.

표준 라이브러리만 쓴다. 배포 스크립트가 이 파일을 stdin으로 컨테이너 안 Python에 넘겨 실행하므로
(`python - backup ...`) 이미지 버전과 상관없이 같은 코드가 돈다. 이 모듈은 bongpal 패키지의 다른
모듈을 import하지 않는다.

사용법:
    python -m bongpal.dbtool backup <db> <대상파일>
    python -m bongpal.dbtool restore <백업파일> <db>
    python -m bongpal.dbtool check <파일>

복구는 반드시 봇이 멈춘 상태에서 한다. 원래 DB 옆에 남은 `-wal`/`-shm` 파일은 복구된 DB와
맞지 않으므로 지운다. 남겨 두면 SQLite가 다음 연결에서 낡은 WAL을 복구된 DB에 재생해 데이터가
섞이거나 깨진다.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


class DbToolError(Exception):
    pass


def integrity_ok(path: str | os.PathLike) -> bool:
    if not Path(path).is_file():
        return False
    try:
        conn = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
        finally:
            conn.close()
    except sqlite3.DatabaseError:
        return False
    return row is not None and row[0] == "ok"


def _fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDWR)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def backup(db_path: str | os.PathLike, dest: str | os.PathLike) -> Path:
    """실행 중인 DB를 온라인 백업한다. 결과는 WAL 없이 단독으로 열리는 파일 하나다."""
    db_path, dest = Path(db_path), Path(dest)
    if not db_path.is_file():
        raise DbToolError(f"DB 파일이 없습니다: {db_path}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".partial")
    tmp.unlink(missing_ok=True)
    src = sqlite3.connect(db_path)
    try:
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
    finally:
        src.close()
    if not integrity_ok(tmp):
        tmp.unlink(missing_ok=True)
        raise DbToolError("백업 파일 무결성 검사 실패")
    _fsync_file(tmp)
    os.replace(tmp, dest)
    return dest


def restore(backup_path: str | os.PathLike, db_path: str | os.PathLike) -> None:
    """백업으로 DB를 교체한다. 봇이 멈춘 상태에서만 부른다."""
    backup_path, db_path = Path(backup_path), Path(db_path)
    if not integrity_ok(backup_path):
        raise DbToolError(f"복구할 백업이 없거나 손상됐습니다: {backup_path}")

    tmp = db_path.with_name(db_path.name + ".restoring")
    tmp.unlink(missing_ok=True)
    tmp.write_bytes(backup_path.read_bytes())
    _fsync_file(tmp)

    for suffix in SIDECAR_SUFFIXES:
        Path(str(db_path) + suffix).unlink(missing_ok=True)
    os.replace(tmp, db_path)
    for suffix in SIDECAR_SUFFIXES:
        Path(str(db_path) + suffix).unlink(missing_ok=True)

    if not integrity_ok(db_path):
        raise DbToolError("복구 후 무결성 검사 실패")


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    cmd, args = argv[0], argv[1:]
    try:
        if cmd == "backup" and len(args) == 2:
            backup(args[0], args[1])
            print("백업 완료")
        elif cmd == "restore" and len(args) == 2:
            restore(args[0], args[1])
            print("복구 완료")
        elif cmd == "check" and len(args) == 1:
            ok = integrity_ok(args[0])
            print("ok" if ok else "손상 또는 없음")
            return 0 if ok else 1
        else:
            print(__doc__, file=sys.stderr)
            return 2
    except DbToolError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
