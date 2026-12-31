from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bongpal.collector import (
    FetchedMessage,
    collect_channel,
    discord_snowflake_for_time,
    get_checkpoint,
    get_stored_message_ids_in_window,
    purge_channel_content,
    purge_expired_content,
    rescan_for_deletions,
    store_message,
    sync_channel_registry,
    upsert_channel,
)
from bongpal.db.migrate import connect, run_migrations

NOW = datetime(2026, 12, 31, tzinfo=UTC)


@pytest.fixture
def conn(tmp_path: Path):
    c = connect(str(tmp_path / "bongpal.db"))
    run_migrations(c)
    upsert_channel(c, "chan-1", "공지", "text", None)
    yield c
    c.close()


def _msg(
    id_: str, created_at: datetime, content: str = "안녕", author: str = "user-1"
) -> FetchedMessage:
    return FetchedMessage(
        id=id_,
        channel_id="chan-1",
        author_id=author,
        content=content,
        created_at=created_at.isoformat(),
    )


def test_sync_channel_registry_does_not_announce_initial_seed(tmp_path: Path) -> None:
    fresh_conn = connect(str(tmp_path / "fresh.db"))
    run_migrations(fresh_conn)
    newly_added = sync_channel_registry(
        fresh_conn, [("chan-2", "채팅", "text", None), ("chan-3", "가상부서", "text", None)]
    )
    fresh_conn.close()
    assert newly_added == []


def test_sync_channel_registry_announces_channel_added_later(conn) -> None:
    sync_channel_registry(conn, [("chan-2", "채팅", "text", None)])
    newly_added = sync_channel_registry(
        conn, [("chan-2", "채팅", "text", None), ("chan-4", "새부서", "text", None)]
    )
    assert newly_added == ["chan-4"]
    row = conn.execute(
        "SELECT mention_pending FROM channels WHERE channel_id = 'chan-4'"
    ).fetchone()
    assert row[0] == 1


@pytest.mark.asyncio
async def test_collect_channel_is_idempotent_no_duplicates(conn) -> None:
    async def fetch_after(after_id):
        for i in range(3):
            yield _msg(f"{1000 + i}", NOW - timedelta(hours=i))

    count1 = await collect_channel(
        conn,
        "chan-1",
        fetch_after=fetch_after,
        now=NOW,
        initial_backfill_days=14,
        rescan_days=7,
    )
    count2 = await collect_channel(
        conn,
        "chan-1",
        fetch_after=fetch_after,
        now=NOW,
        initial_backfill_days=14,
        rescan_days=7,
    )
    assert count1 == 3
    assert count2 == 3  # 다시 수집은 하지만
    total_rows = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    assert total_rows == 3  # 중복 저장되지 않는다


@pytest.mark.asyncio
async def test_collect_channel_checkpoint_does_not_pass_failure_point(conn) -> None:
    class Boom(Exception):
        pass

    async def fetch_after(after_id):
        yield _msg("1000", NOW)
        yield _msg("1001", NOW)
        raise Boom("네트워크 끊김")

    with pytest.raises(Boom):
        await collect_channel(
            conn,
            "chan-1",
            fetch_after=fetch_after,
            now=NOW,
            initial_backfill_days=14,
            rescan_days=7,
        )

    assert get_checkpoint(conn, "chan-1") == "1001"
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2


@pytest.mark.asyncio
async def test_rescan_detects_deletion_only_after_full_successful_pass(conn) -> None:
    store_message(conn, _msg("1000", NOW - timedelta(days=1)))
    store_message(conn, _msg("1001", NOW - timedelta(days=1)))

    async def fetch_window_missing_one():
        yield _msg("1000", NOW - timedelta(days=1))
        # 1001은 더 이상 돌아오지 않는다 -> 삭제로 판단

    deleted = await rescan_for_deletions(
        conn, "chan-1", fetch_window=fetch_window_missing_one, now=NOW, rescan_days=7
    )
    assert deleted == 1
    row = conn.execute(
        "SELECT content, deleted_at FROM messages WHERE message_id = '1001'"
    ).fetchone()
    assert row[0] is None
    assert row[1] is not None


@pytest.mark.asyncio
async def test_rescan_failure_does_not_mark_anything_deleted(conn) -> None:
    store_message(conn, _msg("1000", NOW - timedelta(days=1)))

    class Boom(Exception):
        pass

    async def failing_fetch_window():
        if False:
            yield  # pragma: no cover - 제너레이터로 만들기 위한 장치
        raise Boom("API 오류")

    with pytest.raises(Boom):
        await rescan_for_deletions(
            conn, "chan-1", fetch_window=failing_fetch_window, now=NOW, rescan_days=7
        )

    row = conn.execute(
        "SELECT content, deleted_at FROM messages WHERE message_id = '1000'"
    ).fetchone()
    assert row[0] is not None
    assert row[1] is None


def test_purge_channel_content_clears_all_bodies_immediately(conn) -> None:
    store_message(conn, _msg("1000", NOW))
    store_message(conn, _msg("1001", NOW))
    purged = purge_channel_content(conn, "chan-1", NOW.isoformat())
    assert purged == 2
    rows = conn.execute("SELECT content FROM messages").fetchall()
    assert all(r[0] is None for r in rows)


def test_purge_expired_content_only_clears_old_messages(conn) -> None:
    store_message(conn, _msg("1000", NOW - timedelta(days=31)))
    store_message(conn, _msg("1001", NOW - timedelta(days=1)))
    purged = purge_expired_content(conn, NOW, retention_days=30)
    assert purged == 1
    old = conn.execute("SELECT content FROM messages WHERE message_id='1000'").fetchone()[0]
    recent = conn.execute("SELECT content FROM messages WHERE message_id='1001'").fetchone()[0]
    assert old is None
    assert recent is not None


def test_discord_snowflake_for_time_is_monotonic_with_wall_clock() -> None:
    earlier = discord_snowflake_for_time(NOW - timedelta(days=1))
    later = discord_snowflake_for_time(NOW)
    assert int(earlier) < int(later)


def test_get_stored_message_ids_in_window_excludes_deleted(conn) -> None:
    store_message(conn, _msg("1000", NOW))
    store_message(conn, _msg("1001", NOW))
    purge_channel_content(conn, "chan-1", NOW.isoformat())  # 본문만 지움, 삭제 아님
    ids = get_stored_message_ids_in_window(conn, "chan-1", (NOW - timedelta(days=1)).isoformat())
    assert ids == {"1000", "1001"}
