"""메시지 수집.

- 수집 대상은 `guild.build_resolution`이 정한 최상위 채널과 그 공개 스레드/포럼 포스트다.
- 수집 단위(`sources`)마다 체크포인트를 둔다. 한 페이지(최대 100개)를 저장하는 트랜잭션 안에서만
  체크포인트를 그 페이지의 마지막 ID로 올린다. 중간에 실패해도 저장된 지점을 넘어가지 않는다.
- 같은 메시지는 ID가 기본 키라 두 번 저장되지 않는다.
- 최근 `RESCAN_DAYS`일을 다시 조회해 수정/삭제를 반영한다. 조회가 끝까지 성공했을 때만 "안 보이는
  메시지 = 삭제"로 판단한다. API 실패는 삭제가 아니다.
- 채널이 제외되면(제외 목록, 공개 범위, 채널 삭제) 즉시 수집을 멈추고 그 채널(스레드 포함) 메시지
  본문을 지운다.

네트워크 호출은 `rest` 인자로 받는다. 운영에서는 `discord_api.DiscordRest`,
테스트에서는 같은 메서드를 가진 가짜 객체다.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from bongpal.db import transaction
from bongpal.discord_api import DiscordFetchError
from bongpal.guild import ChannelInfo, ResolutionResult, match_exclusion_names
from bongpal.timeutil import iso, parse_iso, snowflake_from_time

logger = logging.getLogger("bongpal.collector")

PAGE_SIZE = 100
# 저장할 메시지 종류: 일반(0), 답장(19). 시스템 메시지(입장, 핀 등)는 저장하지 않는다.
STORED_MESSAGE_TYPES = frozenset({0, 19})
MESSAGE_SOURCE_KINDS = ("text", "announcement", "thread")


@dataclass
class CollectStats:
    stored: int = 0
    edited: int = 0
    deleted: int = 0
    purged_retention: int = 0
    newly_excluded: list[tuple[str, str]] = field(default_factory=list)  # (채널 ID, 사유)
    errors: list[str] = field(default_factory=list)  # 채널 ID와 상태 코드만(본문 없음)


# --- 제외 목록 --------------------------------------------------------------------

SEEDED_KEY = "exclusions_seeded"


def _meta_get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM app_meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def seed_exclusions(
    conn: sqlite3.Connection, names: list[str], channels: list[ChannelInfo], now: datetime
) -> list[str]:
    """최초 1회 `.env`의 EXCLUDED_CHANNELS를 DB에 넣는다. 매칭 안 된 이름이 있으면 seed하지 않고
    그 이름들을 돌려준다(호출자가 수집을 거부한다). 이미 seed했으면 아무것도 하지 않는다."""
    if _meta_get(conn, SEEDED_KEY) is not None:
        return []
    matched, missing = match_exclusion_names(names, channels)
    if missing:
        return missing
    with transaction(conn):
        for c in matched:
            conn.execute(
                "INSERT OR IGNORE INTO channel_exclusions"
                " (target_id, target_kind, name, reason, source, created_at)"
                " VALUES (?, ?, ?, 'ENV_SEED', 'env', ?)",
                (c.id, "category" if c.type == "category" else "channel", c.name, iso(now)),
            )
        conn.execute("INSERT INTO app_meta (key, value) VALUES (?, ?)", (SEEDED_KEY, iso(now)))
    return []


def excluded_ids(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute("SELECT target_id FROM channel_exclusions")}


def add_exclusion(
    conn: sqlite3.Connection, channel: ChannelInfo, actor_id: str, now: datetime
) -> bool:
    with transaction(conn):
        cur = conn.execute(
            "INSERT OR IGNORE INTO channel_exclusions"
            " (target_id, target_kind, name, reason, source, created_at)"
            " VALUES (?, ?, ?, 'COMMAND', ?, ?)",
            (
                channel.id,
                "category" if channel.type == "category" else "channel",
                channel.name,
                actor_id,
                iso(now),
            ),
        )
    return cur.rowcount == 1


def remove_exclusion(conn: sqlite3.Connection, target_id: str) -> bool:
    with transaction(conn):
        cur = conn.execute("DELETE FROM channel_exclusions WHERE target_id = ?", (target_id,))
    return cur.rowcount == 1


def list_exclusions(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT target_id, target_kind, name, reason, source, created_at"
        " FROM channel_exclusions ORDER BY created_at"
    ).fetchall()


# --- 수집 단위 동기화 -------------------------------------------------------------


def _purge_top_channel(conn: sqlite3.Connection, top_id: str, reason: str, now: datetime) -> None:
    conn.execute(
        "UPDATE sources SET state = 'EXCLUDED', excluded_reason = ?, announce_pending = 0,"
        " updated_at = ? WHERE top_channel_id = ?",
        (reason, iso(now), top_id),
    )
    conn.execute(
        "UPDATE messages SET content = NULL, purged_reason = COALESCE(purged_reason, 'EXCLUDED')"
        " WHERE top_channel_id = ? AND content IS NOT NULL",
        (top_id,),
    )


def exclude_now(conn: sqlite3.Connection, top_id: str, reason: str, now: datetime) -> None:
    """채널을 즉시 제외한다: 수집 중단 + 본문 삭제. `/channel exclude`도 이 함수를 쓴다."""
    with transaction(conn):
        _purge_top_channel(conn, top_id, reason, now)


def sync_sources(
    conn: sqlite3.Connection,
    resolution: ResolutionResult,
    now: datetime,
    backfill_days: int,
) -> list[tuple[str, str]]:
    """해석 결과를 `sources`에 반영한다. 새로 제외된 (채널 ID, 사유) 목록을 돌려준다."""
    collected = set(resolution.collected_channel_ids)
    skipped = dict(resolution.skipped)
    backfill_start = snowflake_from_time(now - timedelta(days=backfill_days))
    by_id = {c.id: c for c in resolution.channels}

    newly_excluded: list[tuple[str, str]] = []
    with transaction(conn):
        active_tops = {
            row[0]
            for row in conn.execute(
                "SELECT id FROM sources WHERE id = top_channel_id AND state = 'ACTIVE'"
            )
        }
        # 수집 대상이 아니게 된 채널: 제외 사유가 있으면 그 사유, 사라졌으면 GONE
        for top_id in active_tops - collected:
            reason = skipped.get(top_id, "GONE")
            _purge_top_channel(conn, top_id, reason, now)
            newly_excluded.append((top_id, reason))

        for cid in collected:
            info = by_id.get(cid)
            name = info.name if info else ""
            kind = info.type if info else "text"
            row = conn.execute(
                "SELECT state, checkpoint_id FROM sources WHERE id = ?", (cid,)
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO sources (id, top_channel_id, kind, name, state, checkpoint_id,"
                    " first_collected_at, announce_pending, updated_at)"
                    " VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?, 1, ?)",
                    (cid, cid, kind, name, backfill_start, iso(now), iso(now)),
                )
            elif row["state"] != "ACTIVE":
                # 다시 수집 대상이 됨: 백필 범위보다 오래된 지점부터 다시 읽지는 않는다.
                checkpoint = max(int(row["checkpoint_id"] or 0), int(backfill_start))
                conn.execute(
                    "UPDATE sources SET state = 'ACTIVE', excluded_reason = NULL,"
                    " checkpoint_id = ?, first_collected_at = ?, announce_pending = 1,"
                    " name = ?, kind = ?, updated_at = ? WHERE id = ?",
                    (str(checkpoint), iso(now), name, kind, iso(now), cid),
                )
                # 부모가 다시 수집되면 스레드도 다시 수집한다(스레드 목록 갱신 때 확인).
                conn.execute(
                    "UPDATE sources SET state = 'ACTIVE', excluded_reason = NULL, updated_at = ?"
                    " WHERE top_channel_id = ? AND id != ?",
                    (iso(now), cid, cid),
                )
            else:
                conn.execute(
                    "UPDATE sources SET name = ?, kind = ?, updated_at = ? WHERE id = ?",
                    (name, kind, iso(now), cid),
                )
    return newly_excluded


async def sync_threads(
    conn: sqlite3.Connection,
    rest,
    guild_id: str,
    now: datetime,
    backfill_days: int,
    stats: CollectStats,
) -> None:
    """수집 중인 채널의 공개 스레드/포럼 포스트를 `sources`에 넣는다. 비공개 스레드는 REST
    단계에서 걸러진다."""
    tops = {
        row["id"]: row["kind"]
        for row in conn.execute(
            "SELECT id, kind FROM sources WHERE id = top_channel_id AND state = 'ACTIVE'"
        )
    }
    if not tops:
        return
    since = now - timedelta(days=backfill_days)
    backfill_start = snowflake_from_time(since)

    threads: dict[str, dict] = {}
    try:
        for t in await rest.active_threads(guild_id):
            threads[str(t["id"])] = t
    except DiscordFetchError as exc:
        stats.errors.append(f"활성 스레드 조회 실패: {exc}")
    for top_id in tops:
        try:
            for t in await rest.archived_public_threads(top_id, iso(since)):
                threads.setdefault(str(t["id"]), t)
        except DiscordFetchError as exc:
            stats.errors.append(f"보관 스레드 조회 실패 ({top_id}): {exc}")

    with transaction(conn):
        for tid, t in threads.items():
            parent = str(t.get("parent_id") or "")
            if parent not in tops:
                continue
            conn.execute(
                "INSERT INTO sources (id, top_channel_id, kind, name, state, checkpoint_id,"
                " first_collected_at, announce_pending, updated_at)"
                " VALUES (?, ?, 'thread', ?, 'ACTIVE', ?, ?, 0, ?)"
                " ON CONFLICT(id) DO UPDATE SET name = excluded.name,"
                " updated_at = excluded.updated_at",
                (tid, parent, t.get("name") or "", backfill_start, iso(now), iso(now)),
            )


# --- 메시지 저장 ------------------------------------------------------------------


def _author_name(author: dict) -> str:
    return author.get("global_name") or author.get("username") or "알 수 없음"


def _message_row(raw: dict, source_id: str, top_id: str) -> tuple:
    mentions = [{"id": str(u["id"]), "name": _author_name(u)} for u in raw.get("mentions", [])]
    ref = raw.get("message_reference") or {}
    return (
        str(raw["id"]),
        source_id,
        top_id,
        str(raw["author"]["id"]),
        _author_name(raw["author"]),
        raw.get("content") or "",
        iso(parse_iso(raw["timestamp"])),
        iso(parse_iso(raw["edited_timestamp"])) if raw.get("edited_timestamp") else None,
        json.dumps(mentions, ensure_ascii=False),
        str(ref["message_id"]) if ref.get("message_id") else None,
    )


def _should_store(raw: dict, bot_user_id: str) -> bool:
    if str(raw.get("author", {}).get("id")) == bot_user_id:
        return False
    return int(raw.get("type", 0)) in STORED_MESSAGE_TYPES


def store_page(
    conn: sqlite3.Connection,
    source_id: str,
    top_id: str,
    page: list[dict],
    bot_user_id: str,
    retention_cutoff: datetime,
) -> int:
    """한 페이지를 저장하고 같은 트랜잭션에서 체크포인트를 올린다. 저장한 개수를 돌려준다."""
    if not page:
        return 0
    stored = 0
    last_id = max(int(m["id"]) for m in page)
    with transaction(conn):
        for raw in page:
            if not _should_store(raw, bot_user_id):
                continue
            row = _message_row(raw, source_id, top_id)
            cur = conn.execute(
                "INSERT OR IGNORE INTO messages (id, source_id, top_channel_id, author_id,"
                " author_name, content, created_at, edited_at, mentions, reply_to_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                row,
            )
            stored += cur.rowcount
            if cur.rowcount and parse_iso(row[6]) < retention_cutoff:
                conn.execute(
                    "UPDATE messages SET content = NULL, purged_reason = 'RETENTION' WHERE id = ?",
                    (row[0],),
                )
        conn.execute(
            "UPDATE sources SET checkpoint_id = ? WHERE id = ? AND"
            " CAST(checkpoint_id AS INTEGER) < ?",
            (str(last_id), source_id, last_id),
        )
    return stored


def _is_active(conn: sqlite3.Connection, source_id: str) -> bool:
    row = conn.execute("SELECT state FROM sources WHERE id = ?", (source_id,)).fetchone()
    return row is not None and row["state"] == "ACTIVE"


async def collect_source(
    conn: sqlite3.Connection,
    rest,
    source_id: str,
    top_id: str,
    bot_user_id: str,
    retention_cutoff: datetime,
    stats: CollectStats,
    max_pages: int | None = None,
) -> None:
    pages = 0
    while max_pages is None or pages < max_pages:
        # 수집 도중 `/channel exclude` 등으로 제외되면 다음 페이지를 받지 않는다.
        if not _is_active(conn, source_id):
            return
        row = conn.execute(
            "SELECT checkpoint_id FROM sources WHERE id = ?", (source_id,)
        ).fetchone()
        try:
            page = await rest.messages_after(source_id, row["checkpoint_id"], PAGE_SIZE)
        except DiscordFetchError as exc:
            stats.errors.append(f"메시지 조회 실패 ({source_id}): {exc}")
            return
        if not _is_active(conn, source_id):
            return
        stats.stored += store_page(conn, source_id, top_id, page, bot_user_id, retention_cutoff)
        pages += 1
        if len(page) < PAGE_SIZE:
            return


async def rescan_source(
    conn: sqlite3.Connection,
    rest,
    source_id: str,
    window_start: str,
    stats: CollectStats,
    now: datetime,
) -> None:
    """`window_start` 이후 ~ 체크포인트까지 다시 조회해 수정/삭제를 반영한다."""
    row = conn.execute("SELECT checkpoint_id FROM sources WHERE id = ?", (source_id,)).fetchone()
    checkpoint = int(row["checkpoint_id"] or 0)
    if checkpoint <= int(window_start):
        return

    seen: dict[str, dict] = {}
    after = window_start
    try:
        while True:
            page = await rest.messages_after(source_id, after, PAGE_SIZE)
            for raw in page:
                if int(raw["id"]) <= checkpoint:
                    seen[str(raw["id"])] = raw
            if len(page) < PAGE_SIZE or max(int(m["id"]) for m in page) >= checkpoint:
                break
            after = str(max(int(m["id"]) for m in page))
    except DiscordFetchError as exc:
        # 끝까지 확인하지 못했으므로 아무것도 삭제로 보지 않는다.
        stats.errors.append(f"재조회 실패 ({source_id}): {exc}")
        return

    if not _is_active(conn, source_id):
        return
    with transaction(conn):
        stored = conn.execute(
            "SELECT id, content, edited_at FROM messages WHERE source_id = ?"
            " AND CAST(id AS INTEGER) > ? AND CAST(id AS INTEGER) <= ? AND deleted_at IS NULL",
            (source_id, int(window_start), checkpoint),
        ).fetchall()
        for msg in stored:
            raw = seen.get(msg["id"])
            if raw is None:
                conn.execute(
                    "UPDATE messages SET content = NULL, deleted_at = ?,"
                    " purged_reason = COALESCE(purged_reason, 'DELETED') WHERE id = ?",
                    (iso(now), msg["id"]),
                )
                stats.deleted += 1
                continue
            edited = (
                iso(parse_iso(raw["edited_timestamp"])) if raw.get("edited_timestamp") else None
            )
            if edited and edited != msg["edited_at"] and msg["content"] is not None:
                conn.execute(
                    "UPDATE messages SET content = ?, edited_at = ? WHERE id = ?",
                    (raw.get("content") or "", edited, msg["id"]),
                )
                stats.edited += 1


def purge_retention(conn: sqlite3.Connection, now: datetime, retention_days: int) -> int:
    cutoff = iso(now - timedelta(days=retention_days))
    with transaction(conn):
        cur = conn.execute(
            "UPDATE messages SET content = NULL, purged_reason = 'RETENTION'"
            " WHERE content IS NOT NULL AND created_at < ?",
            (cutoff,),
        )
    return cur.rowcount


# --- 실시간 이벤트 ----------------------------------------------------------------


def apply_realtime_edit(
    conn: sqlite3.Connection, message_id: str, content: str | None, edited_at: datetime
) -> bool:
    if content is None:
        return False
    with transaction(conn):
        cur = conn.execute(
            "UPDATE messages SET content = ?, edited_at = ?"
            " WHERE id = ? AND content IS NOT NULL AND deleted_at IS NULL",
            (content, iso(edited_at), message_id),
        )
    return cur.rowcount == 1


def apply_realtime_delete(conn: sqlite3.Connection, message_ids: list[str], now: datetime) -> int:
    with transaction(conn):
        count = 0
        for mid in message_ids:
            cur = conn.execute(
                "UPDATE messages SET content = NULL, deleted_at = ?,"
                " purged_reason = COALESCE(purged_reason, 'DELETED')"
                " WHERE id = ? AND deleted_at IS NULL",
                (iso(now), mid),
            )
            count += cur.rowcount
    return count


# --- 전체 수집 --------------------------------------------------------------------


async def collect(
    conn: sqlite3.Connection,
    rest,
    resolution: ResolutionResult,
    *,
    bot_user_id: str,
    now: datetime,
    backfill_days: int,
    rescan_days: int,
    retention_days: int,
) -> CollectStats:
    """해석 결과에 따라 한 번 수집한다. 해석에 문제가 있으면 아무것도 수집하지 않는다."""
    stats = CollectStats()
    if not resolution.ok:
        stats.errors.append("설정 해석 실패로 수집하지 않음")
        return stats

    stats.newly_excluded = sync_sources(conn, resolution, now, backfill_days)
    await sync_threads(conn, rest, resolution.guild_id, now, backfill_days, stats)

    retention_cutoff = now - timedelta(days=retention_days)
    window_start = snowflake_from_time(now - timedelta(days=rescan_days))
    sources = conn.execute(
        "SELECT id, top_channel_id FROM sources WHERE state = 'ACTIVE' AND kind IN (?, ?, ?)"
        " ORDER BY id",
        MESSAGE_SOURCE_KINDS,
    ).fetchall()
    for src in sources:
        await collect_source(
            conn, rest, src["id"], src["top_channel_id"], bot_user_id, retention_cutoff, stats
        )
        if _is_active(conn, src["id"]):
            await rescan_source(conn, rest, src["id"], window_start, stats, now)

    stats.purged_retention = purge_retention(conn, now, retention_days)
    logger.info(
        "수집 완료: 저장 %d, 수정 %d, 삭제 %d, 보관기간 만료 %d, 오류 %d",
        stats.stored,
        stats.edited,
        stats.deleted,
        stats.purged_retention,
        len(stats.errors),
    )
    return stats


# --- 새 채널과 분석 대기열 ----------------------------------------------------


def new_sources(conn: sqlite3.Connection, since: datetime) -> list[str]:
    """`since` 뒤에 새로 모으기 시작한 채널 이름. `/status`에서 보여 준다."""
    return [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sources WHERE state = 'ACTIVE' AND id = top_channel_id"
            " AND first_collected_at >= ? ORDER BY name",
            (iso(since),),
        )
    ]


def pending_messages(conn: sqlite3.Connection, limit: int | None = None) -> list[sqlite3.Row]:
    """아직 분석하지 않은 메시지를 오래된 순으로. 수집 중인 채널의, 본문이 남은 것만."""
    sql = (
        "SELECT m.* FROM messages m JOIN sources s ON s.id = m.source_id"
        " WHERE m.analyzed_at IS NULL AND m.content IS NOT NULL AND m.content != ''"
        " AND s.state = 'ACTIVE' ORDER BY CAST(m.id AS INTEGER)"
    )
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    return conn.execute(sql).fetchall()


def mark_analyzed(conn: sqlite3.Connection, message_ids: list[str], now: datetime) -> None:
    with transaction(conn):
        conn.executemany(
            "UPDATE messages SET analyzed_at = ? WHERE id = ?",
            [(iso(now), mid) for mid in message_ids],
        )


def ai_calls_on(conn: sqlite3.Connection, day: str) -> int:
    row = conn.execute("SELECT calls FROM ai_usage WHERE day = ?", (day,)).fetchone()
    return int(row[0]) if row else 0


def ai_budget(conn: sqlite3.Connection, day: str, limit: int) -> int:
    """오늘 더 쓸 수 있는 AI 호출 수.

    운영자가 특정 날짜에만 한도를 늘려 주려면 app_meta에 `ai_extra:<날짜>`를 넣는다.
    """
    extra = int(_meta_get(conn, f"ai_extra:{day}") or 0)
    return max(0, limit + extra - ai_calls_on(conn, day))


def record_ai_call(conn: sqlite3.Connection, day: str) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO ai_usage (day, calls) VALUES (?, 1)"
            " ON CONFLICT(day) DO UPDATE SET calls = calls + 1",
            (day,),
        )
