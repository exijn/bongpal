"""메시지 수집: 채널 레지스트리, 체크포인트 증분 수집, 재조회를 통한 삭제 감지, 보관 기간 처리.

Discord에 실제로 접속하는 부분(`channel.history(...)`)은 이 모듈에 없다. 대신 호출자가
`FetchedMessage`를 오래된 순으로 내보내는 비동기 이터레이터를 넘겨준다 - 그래서 이 모듈은
discord.py나 네트워크 없이 가짜 이터레이터만으로 단위 테스트할 수 있다.
"""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

FetchWindow = Callable[[], AsyncIterator["FetchedMessage"]]


@dataclass(frozen=True)
class FetchedMessage:
    id: str
    channel_id: str
    author_id: str
    content: str
    created_at: str  # ISO 8601
    edited_at: str | None = None


def discord_snowflake_for_time(dt: datetime) -> str:
    """주어진 시각 이후의 메시지만 걸러낼 때 쓰는 Discord 스노우플레이크 하한값."""
    discord_epoch_ms = 1420070400000
    ms = int(dt.timestamp() * 1000) - discord_epoch_ms
    ms = max(ms, 0)
    return str(ms << 22)


def _snowflake_gt(a: str, b: str) -> bool:
    return int(a) > int(b)


def upsert_channel(
    conn: sqlite3.Connection, channel_id: str, name: str, type_: str, parent_id: str | None
) -> bool:
    """채널을 레지스트리에 등록한다. 새로 추가된 채널이면 True를 반환한다(언급 대상)."""
    row = conn.execute("SELECT 1 FROM channels WHERE channel_id = ?", (channel_id,)).fetchone()
    is_new = row is None
    conn.execute(
        """
        INSERT INTO channels (channel_id, name, type, parent_id, mention_pending)
        VALUES (?, ?, ?, ?, 0)
        ON CONFLICT(channel_id) DO UPDATE SET name = excluded.name, type = excluded.type,
            parent_id = excluded.parent_id
        """,
        (channel_id, name, type_, parent_id),
    )
    conn.commit()
    return is_new


def sync_channel_registry(
    conn: sqlite3.Connection, collected_channels: list[tuple[str, str, str, str | None]]
) -> list[str]:
    """`(channel_id, name, type, parent_id)` 목록을 레지스트리와 맞춘다.

    레지스트리가 비어 있던 최초 실행에서는 아무것도 "새 채널"로 언급하지 않는다(처음 켤 때
    원래 있던 채널 11개를 전부 새로 생겼다고 알리는 건 의미가 없다). 그 이후 실행에서 새로
    나타난 채널만 mention_pending=1로 표시하고 반환한다.
    """
    was_empty = conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0] == 0
    newly_added: list[str] = []
    for channel_id, name, type_, parent_id in collected_channels:
        is_new = upsert_channel(conn, channel_id, name, type_, parent_id)
        if is_new and not was_empty:
            conn.execute(
                "UPDATE channels SET mention_pending = 1 WHERE channel_id = ?", (channel_id,)
            )
            conn.commit()
            newly_added.append(channel_id)
    return newly_added


def get_checkpoint(conn: sqlite3.Connection, channel_id: str) -> str | None:
    row = conn.execute(
        "SELECT last_message_id FROM channel_checkpoints WHERE channel_id = ?", (channel_id,)
    ).fetchone()
    return row[0] if row else None


def set_checkpoint(conn: sqlite3.Connection, channel_id: str, last_message_id: str) -> None:
    conn.execute(
        """
        INSERT INTO channel_checkpoints (channel_id, last_message_id, last_synced_at)
        VALUES (?, ?, datetime('now'))
        ON CONFLICT(channel_id) DO UPDATE SET last_message_id = excluded.last_message_id,
            last_synced_at = excluded.last_synced_at
        """,
        (channel_id, last_message_id),
    )
    conn.commit()


def store_message(conn: sqlite3.Connection, message: FetchedMessage) -> None:
    """메시지를 저장한다. 이미 있으면 본문/수정 시각만 갱신한다(같은 메시지를 다시 수집해도
    중복이 생기지 않는다)."""
    conn.execute(
        """
        INSERT INTO messages (message_id, channel_id, author_id, content, created_at, edited_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(message_id) DO UPDATE SET content = excluded.content,
            edited_at = excluded.edited_at
        WHERE messages.deleted_at IS NULL
        """,
        (
            message.id,
            message.channel_id,
            message.author_id,
            message.content,
            message.created_at,
            message.edited_at,
        ),
    )
    conn.commit()


def mark_message_deleted(conn: sqlite3.Connection, message_id: str, deleted_at: str) -> None:
    conn.execute(
        "UPDATE messages SET content = NULL, deleted_at = ?, content_purged_at = ? "
        "WHERE message_id = ?",
        (deleted_at, deleted_at, message_id),
    )
    conn.commit()


def get_stored_message_ids_in_window(
    conn: sqlite3.Connection, channel_id: str, since_iso: str
) -> set[str]:
    rows = conn.execute(
        "SELECT message_id FROM messages WHERE channel_id = ? AND created_at >= ? "
        "AND deleted_at IS NULL",
        (channel_id, since_iso),
    ).fetchall()
    return {r[0] for r in rows}


def purge_channel_content(conn: sqlite3.Connection, channel_id: str, now_iso: str) -> int:
    """채널이 제외 대상으로 바뀌었을 때, 그 채널의 저장된 본문을 즉시 지운다."""
    cur = conn.execute(
        "UPDATE messages SET content = NULL, content_purged_at = ? "
        "WHERE channel_id = ? AND content IS NOT NULL",
        (now_iso, channel_id),
    )
    conn.commit()
    return cur.rowcount


def purge_expired_content(conn: sqlite3.Connection, now: datetime, retention_days: int) -> int:
    cutoff = (now - timedelta(days=retention_days)).isoformat()
    cur = conn.execute(
        "UPDATE messages SET content = NULL, content_purged_at = ? "
        "WHERE content IS NOT NULL AND created_at <= ?",
        (now.isoformat(), cutoff),
    )
    conn.commit()
    return cur.rowcount


async def collect_channel(
    conn: sqlite3.Connection,
    channel_id: str,
    *,
    fetch_after: Callable[[str | None], AsyncIterator[FetchedMessage]],
    now: datetime,
    initial_backfill_days: int,
    rescan_days: int,
) -> int:
    """채널 하나를 증분 수집한다. `fetch_after(after_id)`는 `after_id`(스노우플레이크,
    없으면 백필 시작점) 이후를 오래된 순으로 내보내는 비동기 이터레이터 콜백이다.

    메시지를 저장할 때마다 체크포인트를 그 메시지까지 올려서 커밋한다 - 중간에 예외가 나도
    체크포인트가 실제로 저장된 지점을 넘어가지 않는다.
    """
    checkpoint = get_checkpoint(conn, channel_id)

    if checkpoint is None:
        after_id = discord_snowflake_for_time(now - timedelta(days=initial_backfill_days))
    else:
        # RESCAN_DAYS 안에서는 체크포인트보다 앞에서부터 다시 읽어 수정 내용을 반영한다.
        rescan_from = discord_snowflake_for_time(now - timedelta(days=rescan_days))
        after_id = rescan_from if _snowflake_gt(checkpoint, rescan_from) else checkpoint

    count = 0
    last_seen_id = checkpoint
    async for message in fetch_after(after_id):
        store_message(conn, message)
        count += 1
        if last_seen_id is None or _snowflake_gt(message.id, last_seen_id):
            last_seen_id = message.id
            set_checkpoint(conn, channel_id, last_seen_id)
    return count


async def rescan_for_deletions(
    conn: sqlite3.Connection,
    channel_id: str,
    *,
    fetch_window: FetchWindow,
    now: datetime,
    rescan_days: int,
) -> int:
    """RESCAN_DAYS 윈도우를 처음부터 끝까지 성공적으로 다시 읽은 뒤에만 삭제를 판단한다.

    `fetch_window()`를 돌리는 도중 예외가 나면 그대로 전파되고, 이 함수는 어떤 메시지도
    삭제 처리하지 않는다 - API 조회 실패를 삭제로 오인하지 않기 위해서다.
    """
    seen_ids: set[str] = set()
    async for message in fetch_window():
        store_message(conn, message)
        seen_ids.add(message.id)

    cutoff = (now - timedelta(days=rescan_days)).isoformat()
    stored_ids = get_stored_message_ids_in_window(conn, channel_id, cutoff)
    deleted_ids = stored_ids - seen_ids
    now_iso = now.isoformat()
    for message_id in deleted_ids:
        mark_message_deleted(conn, message_id, now_iso)
    return len(deleted_ids)


def utcnow() -> datetime:
    return datetime.now(UTC)
