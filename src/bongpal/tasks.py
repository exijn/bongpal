"""업무와 일정.

- 상태 전이는 `TASK_TRANSITIONS`/`EVENT_TRANSITIONS`에 있는 것만 허용한다.
- 모든 변경은 `change_log`에 누가(ai/user/system), 언제, 무엇을 바꿨는지 남는다.
- AI는 업무를 직접 바꾸지 못한다. AI가 할 수 있는 일은 근거가 명확한 신규 등록과 제안(`proposals`)
  생성뿐이다. 기존 항목 변경은 관리자가 제안을 승인할 때 그 관리자 이름으로 반영된다.
- 사람이 바꾼 필드는 `manual_fields`에 남는다. 검증기는 이 필드를 건드리는 AI 제안을 버린다.
- 업무/일정은 바뀔 때마다 `version`이 오른다. 제안 승인 시 버전이 다르면 STALE로 끝난다.
- 근거 메시지가 있고 그 근거가 모두 제외된 채널에서 나왔으면 조회와 브리핑에서 숨긴다.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum

from bongpal.db import transaction
from bongpal.timeutil import iso

TASK_STATUSES = ("PENDING", "IN_PROGRESS", "BLOCKED", "COMPLETED", "CANCELLED")
OPEN_TASK_STATUSES = ("PENDING", "IN_PROGRESS", "BLOCKED")
EVENT_STATUSES = ("SCHEDULED", "CANCELLED")

TASK_TRANSITIONS: dict[str, frozenset[str]] = {
    "PENDING": frozenset({"IN_PROGRESS", "BLOCKED", "COMPLETED", "CANCELLED"}),
    "IN_PROGRESS": frozenset({"PENDING", "BLOCKED", "COMPLETED", "CANCELLED"}),
    "BLOCKED": frozenset({"PENDING", "IN_PROGRESS", "COMPLETED", "CANCELLED"}),
    "COMPLETED": frozenset({"PENDING", "IN_PROGRESS"}),  # 재개
    "CANCELLED": frozenset({"PENDING"}),  # 재개
}
EVENT_TRANSITIONS: dict[str, frozenset[str]] = {
    "SCHEDULED": frozenset({"CANCELLED"}),
    "CANCELLED": frozenset({"SCHEDULED"}),
}

TASK_FIELDS = frozenset({"title", "description", "status", "due_date", "assignees"})
EVENT_FIELDS = frozenset({"title", "description", "status", "start_date", "start_time"})
MAX_TITLE = 200
MAX_DESCRIPTION = 1000


class TaskError(Exception):
    """사용자에게 그대로 보여 줄 수 있는 짧은 한국어 오류."""


class PermissionDenied(TaskError):
    pass


@dataclass(frozen=True)
class Actor:
    type: str  # 'ai' | 'user' | 'system'
    id: str
    is_admin: bool = False
    is_member: bool = False

    @staticmethod
    def ai() -> Actor:
        return Actor("ai", "ai")

    @staticmethod
    def system() -> Actor:
        return Actor("system", "system")


@dataclass
class Task:
    id: int
    title: str
    description: str
    status: str
    due_date: str | None
    origin: str
    version: int
    manual_fields: list[str]
    assignees: list[tuple[str, str]] = field(default_factory=list)  # (user_id, 표시 이름)
    source_message_ids: list[str] = field(default_factory=list)
    created_at: str = ""
    completed_at: str | None = None

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_TASK_STATUSES


@dataclass
class Event:
    id: int
    title: str
    description: str
    status: str
    start_date: str
    start_time: str | None
    origin: str
    version: int
    manual_fields: list[str]
    source_message_ids: list[str] = field(default_factory=list)
    created_at: str = ""


# --- 값 검증 ----------------------------------------------------------------------


def validate_date(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        raise TaskError(f"날짜 형식이 잘못됐어요: {value!r} (YYYY-MM-DD)") from None


def validate_time(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        hh, mm = value.split(":")
        h, m = int(hh), int(mm)
    except (AttributeError, ValueError):
        raise TaskError(f"시각 형식이 잘못됐어요: {value!r} (HH:MM)") from None
    if not (0 <= h < 24 and 0 <= m < 60):
        raise TaskError(f"시각 형식이 잘못됐어요: {value!r} (HH:MM)")
    return f"{h:02d}:{m:02d}"


def _clean_text(value, limit: int, name: str, required: bool) -> str:
    if not isinstance(value, str):
        raise TaskError(f"{name} 값이 잘못됐어요")
    text = " ".join(value.split()) if name == "제목" else value.strip()
    if required and not text:
        raise TaskError(f"{name}이 비어 있어요")
    return text[:limit]


def _normalize_changes(item_type: str, changes: dict) -> dict:
    allowed = TASK_FIELDS if item_type == "task" else EVENT_FIELDS
    unknown = set(changes) - allowed
    if unknown:
        raise TaskError(f"바꿀 수 없는 항목: {', '.join(sorted(unknown))}")
    out: dict = {}
    for key, value in changes.items():
        if key == "title":
            out[key] = _clean_text(value, MAX_TITLE, "제목", required=True)
        elif key == "description":
            out[key] = _clean_text(value or "", MAX_DESCRIPTION, "설명", required=False)
        elif key == "status":
            statuses = TASK_STATUSES if item_type == "task" else EVENT_STATUSES
            if value not in statuses:
                raise TaskError(f"알 수 없는 상태: {value}")
            out[key] = value
        elif key in ("due_date",):
            out[key] = validate_date(value)
        elif key == "start_date":
            if value is None:
                raise TaskError("일정 날짜는 비울 수 없어요")
            out[key] = validate_date(value)
        elif key == "start_time":
            out[key] = validate_time(value)
        elif key == "assignees":
            people = []
            seen = set()
            for person in value or []:
                uid, name = str(person[0]), str(person[1])
                if uid not in seen:
                    seen.add(uid)
                    people.append((uid, name))
            out[key] = people
    return out


# --- 조회 -------------------------------------------------------------------------


def _visible_clause(item_type: str, alias: str) -> str:
    """근거가 없거나, 수집 중인 채널의 근거가 하나라도 있으면 보인다."""
    return (
        f"(NOT EXISTS (SELECT 1 FROM item_sources s WHERE s.item_type = '{item_type}'"
        f" AND s.item_id = {alias}.id)"
        f" OR EXISTS (SELECT 1 FROM item_sources s JOIN messages m ON m.id = s.message_id"
        f" JOIN sources c ON c.id = m.top_channel_id WHERE s.item_type = '{item_type}'"
        f" AND s.item_id = {alias}.id AND c.state = 'ACTIVE'))"
    )


def _sources(conn: sqlite3.Connection, item_type: str, item_id: int) -> list[str]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT message_id FROM item_sources WHERE item_type = ? AND item_id = ?"
            " ORDER BY CAST(message_id AS INTEGER)",
            (item_type, item_id),
        )
    ]


def _task_from_row(conn: sqlite3.Connection, row: sqlite3.Row) -> Task:
    assignees = [
        (r["user_id"], r["display_name"])
        for r in conn.execute(
            "SELECT user_id, display_name FROM task_assignees WHERE task_id = ? ORDER BY rowid",
            (row["id"],),
        )
    ]
    return Task(
        id=row["id"],
        title=row["title"],
        description=row["description"],
        status=row["status"],
        due_date=row["due_date"],
        origin=row["origin"],
        version=row["version"],
        manual_fields=json.loads(row["manual_fields"]),
        assignees=assignees,
        source_message_ids=_sources(conn, "task", row["id"]),
        created_at=row["created_at"],
        completed_at=row["completed_at"],
    )


def _event_from_row(conn: sqlite3.Connection, row: sqlite3.Row) -> Event:
    return Event(
        id=row["id"],
        title=row["title"],
        description=row["description"],
        status=row["status"],
        start_date=row["start_date"],
        start_time=row["start_time"],
        origin=row["origin"],
        version=row["version"],
        manual_fields=json.loads(row["manual_fields"]),
        source_message_ids=_sources(conn, "event", row["id"]),
        created_at=row["created_at"],
    )


def get_task(conn: sqlite3.Connection, task_id: int, include_hidden: bool = False) -> Task | None:
    sql = "SELECT * FROM tasks t WHERE t.id = ?"
    if not include_hidden:
        sql += " AND " + _visible_clause("task", "t")
    row = conn.execute(sql, (task_id,)).fetchone()
    return _task_from_row(conn, row) if row else None


def get_event(
    conn: sqlite3.Connection, event_id: int, include_hidden: bool = False
) -> Event | None:
    sql = "SELECT * FROM events e WHERE e.id = ?"
    if not include_hidden:
        sql += " AND " + _visible_clause("event", "e")
    row = conn.execute(sql, (event_id,)).fetchone()
    return _event_from_row(conn, row) if row else None


def list_tasks(
    conn: sqlite3.Connection,
    statuses: tuple[str, ...] | None = OPEN_TASK_STATUSES,
    assignee_id: str | None = None,
) -> list[Task]:
    sql = "SELECT * FROM tasks t WHERE " + _visible_clause("task", "t")
    args: list = []
    if statuses:
        sql += f" AND t.status IN ({','.join('?' * len(statuses))})"
        args.extend(statuses)
    if assignee_id is not None:
        sql += (
            " AND EXISTS (SELECT 1 FROM task_assignees a WHERE a.task_id = t.id AND a.user_id = ?)"
        )
        args.append(assignee_id)
    sql += " ORDER BY t.due_date IS NULL, t.due_date, t.id"
    return [_task_from_row(conn, r) for r in conn.execute(sql, args)]


def list_events(
    conn: sqlite3.Connection, start: str, end: str, include_cancelled: bool = False
) -> list[Event]:
    """start <= 날짜 <= end 인 일정."""
    sql = "SELECT * FROM events e WHERE e.start_date BETWEEN ? AND ? AND " + _visible_clause(
        "event", "e"
    )
    if not include_cancelled:
        sql += " AND e.status = 'SCHEDULED'"
    sql += " ORDER BY e.start_date, e.start_time IS NULL, e.start_time, e.id"
    return [_event_from_row(conn, r) for r in conn.execute(sql, (start, end))]


def tasks_created_between(conn: sqlite3.Connection, start: str, end: str) -> list[Task]:
    sql = "SELECT * FROM tasks t WHERE t.created_at >= ? AND t.created_at < ? AND "
    sql += _visible_clause("task", "t") + " ORDER BY t.id"
    return [_task_from_row(conn, r) for r in conn.execute(sql, (start, end))]


def tasks_completed_between(conn: sqlite3.Connection, start: str, end: str) -> list[Task]:
    sql = "SELECT * FROM tasks t WHERE t.status = 'COMPLETED' AND t.completed_at >= ?"
    sql += " AND t.completed_at < ? AND " + _visible_clause("task", "t") + " ORDER BY t.id"
    return [_task_from_row(conn, r) for r in conn.execute(sql, (start, end))]


def history(conn: sqlite3.Connection, item_type: str, item_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM change_log WHERE item_type = ? AND item_id = ? ORDER BY id",
        (item_type, item_id),
    ).fetchall()


# --- 변경 -------------------------------------------------------------------------


def _log(
    conn: sqlite3.Connection,
    item_type: str,
    item_id: int,
    action: str,
    actor: Actor,
    now: datetime,
    field_name: str | None = None,
    old=None,
    new=None,
    proposal_id: int | None = None,
) -> None:
    def enc(v):
        if v is None:
            return None
        return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)

    conn.execute(
        "INSERT INTO change_log (item_type, item_id, action, field, old_value, new_value,"
        " actor_type, actor_id, proposal_id, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            item_type,
            item_id,
            action,
            field_name,
            enc(old),
            enc(new),
            actor.type,
            actor.id,
            proposal_id,
            iso(now),
        ),
    )


def _add_sources(conn, item_type: str, item_id: int, message_ids: list[str]) -> None:
    conn.executemany(
        "INSERT OR IGNORE INTO item_sources (item_type, item_id, message_id) VALUES (?, ?, ?)",
        [(item_type, item_id, str(m)) for m in message_ids],
    )


def _require_member(actor: Actor) -> None:
    if actor.type == "user" and not (actor.is_member or actor.is_admin):
        raise PermissionDenied("학생회 구성원만 쓸 수 있어요")


def can_modify_task(task: Task, actor: Actor) -> bool:
    """업무 수정/완료: 담당자와 관리자만. 담당자가 없으면 관리자만."""
    if actor.type == "system":
        return True
    if actor.type != "user":
        return False
    if actor.is_admin:
        return True
    return actor.is_member and any(uid == actor.id for uid, _ in task.assignees)


def create_task(
    conn: sqlite3.Connection,
    *,
    title: str,
    actor: Actor,
    now: datetime,
    description: str = "",
    due_date: str | None = None,
    assignees: list[tuple[str, str]] | None = None,
    source_message_ids: list[str] | None = None,
    dedupe_key: str | None = None,
    proposal_id: int | None = None,
) -> int | None:
    """업무를 만든다. `dedupe_key`가 이미 있으면 만들지 않고 None을 돌려준다."""
    _require_member(actor)
    values = _normalize_changes(
        "task",
        {
            "title": title,
            "description": description,
            "due_date": due_date,
            "assignees": assignees or [],
        },
    )
    origin = "AI" if actor.type == "ai" or proposal_id is not None else "MANUAL"
    # 사람이 만들었거나 승인한 값은 사람이 확정한 값이다.
    manual = [] if actor.type == "ai" else ["title", "description", "due_date", "assignees"]
    with transaction(conn):
        cur = conn.execute(
            "INSERT OR IGNORE INTO tasks (title, description, status, due_date, origin, created_by,"
            " manual_fields, version, dedupe_key, created_at, updated_at)"
            " VALUES (?, ?, 'PENDING', ?, ?, ?, ?, 1, ?, ?, ?)",
            (
                values["title"],
                values["description"],
                values["due_date"],
                origin,
                actor.id,
                json.dumps(manual),
                dedupe_key,
                iso(now),
                iso(now),
            ),
        )
        if cur.rowcount == 0:
            return None
        task_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO task_assignees (task_id, user_id, display_name) VALUES (?, ?, ?)",
            [(task_id, uid, name) for uid, name in values["assignees"]],
        )
        _add_sources(conn, "task", task_id, source_message_ids or [])
        _log(conn, "task", task_id, "create", actor, now, new=values, proposal_id=proposal_id)
    return task_id


def create_event(
    conn: sqlite3.Connection,
    *,
    title: str,
    start_date: str,
    actor: Actor,
    now: datetime,
    description: str = "",
    start_time: str | None = None,
    source_message_ids: list[str] | None = None,
    dedupe_key: str | None = None,
    proposal_id: int | None = None,
) -> int | None:
    _require_member(actor)
    values = _normalize_changes(
        "event",
        {
            "title": title,
            "description": description,
            "start_date": start_date,
            "start_time": start_time,
        },
    )
    origin = "AI" if actor.type == "ai" or proposal_id is not None else "MANUAL"
    manual = [] if actor.type == "ai" else ["title", "description", "start_date", "start_time"]
    with transaction(conn):
        cur = conn.execute(
            "INSERT OR IGNORE INTO events (title, description, status, start_date, start_time,"
            " origin, created_by, manual_fields, version, dedupe_key, created_at, updated_at)"
            " VALUES (?, ?, 'SCHEDULED', ?, ?, ?, ?, ?, 1, ?, ?, ?)",
            (
                values["title"],
                values["description"],
                values["start_date"],
                values["start_time"],
                origin,
                actor.id,
                json.dumps(manual),
                dedupe_key,
                iso(now),
                iso(now),
            ),
        )
        if cur.rowcount == 0:
            return None
        event_id = cur.lastrowid
        _add_sources(conn, "event", event_id, source_message_ids or [])
        _log(conn, "event", event_id, "create", actor, now, new=values, proposal_id=proposal_id)
    return event_id


def _check_transition(item_type: str, old: str, new: str) -> None:
    table = TASK_TRANSITIONS if item_type == "task" else EVENT_TRANSITIONS
    if new != old and new not in table[old]:
        raise TaskError(f"{old}에서 {new}(으)로 바꿀 수 없어요")


def update_task(
    conn: sqlite3.Connection,
    task_id: int,
    changes: dict,
    *,
    actor: Actor,
    now: datetime,
    expected_version: int | None = None,
    proposal_id: int | None = None,
    _undo: bool = False,
) -> Task:
    if actor.type == "ai":
        raise PermissionDenied("AI는 업무를 직접 바꿀 수 없어요")
    values = _normalize_changes("task", changes)
    with transaction(conn):
        task = get_task(conn, task_id, include_hidden=actor.type == "system")
        if task is None:
            raise TaskError(f"업무 #{task_id}을(를) 찾을 수 없어요")
        if not can_modify_task(task, actor):
            raise PermissionDenied("이 업무는 담당자나 관리자만 바꿀 수 있어요")
        if expected_version is not None and task.version != expected_version:
            raise TaskError("그사이 업무가 바뀌었어요")

        current = {
            "title": task.title,
            "description": task.description,
            "status": task.status,
            "due_date": task.due_date,
            "assignees": task.assignees,
        }
        diff = {k: v for k, v in values.items() if current[k] != v}
        if not diff:
            return task
        if "status" in diff and not _undo:
            _check_transition("task", task.status, diff["status"])

        for key, new in diff.items():
            if key == "assignees":
                conn.execute("DELETE FROM task_assignees WHERE task_id = ?", (task_id,))
                conn.executemany(
                    "INSERT INTO task_assignees (task_id, user_id, display_name) VALUES (?, ?, ?)",
                    [(task_id, uid, name) for uid, name in new],
                )
            else:
                conn.execute(f"UPDATE tasks SET {key} = ? WHERE id = ?", (new, task_id))
            _log(conn, "task", task_id, "update", actor, now, key, current[key], new, proposal_id)

        if "status" in diff:
            completed_at = iso(now) if diff["status"] == "COMPLETED" else None
            conn.execute("UPDATE tasks SET completed_at = ? WHERE id = ?", (completed_at, task_id))
        manual = task.manual_fields
        if actor.type == "user":
            manual = sorted(set(manual) | set(diff))
        conn.execute(
            "UPDATE tasks SET version = version + 1, updated_at = ?, manual_fields = ?"
            " WHERE id = ?",
            (iso(now), json.dumps(manual), task_id),
        )
        updated = get_task(conn, task_id, include_hidden=True)
    assert updated is not None
    return updated


def last_status_change(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM change_log WHERE item_type = 'task' AND item_id = ? AND field = 'status'"
        " ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()


def undo_completion(
    conn: sqlite3.Connection, task_id: int, *, actor: Actor, now: datetime, expected_version: int
) -> Task:
    """방금 한 완료를 이전 상태로 되돌린다. 그 뒤로 업무가 바뀌었으면 거절한다.

    되돌린 것도 `change_log`에 새 변경으로 남는다. 막힘에서 완료한 업무도 막힘으로 돌아간다.
    """
    with transaction(conn):
        task = get_task(conn, task_id)
        if task is None:
            raise TaskError("업무를 찾을 수 없어요")
        if not can_modify_task(task, actor):
            raise PermissionDenied("이 업무는 담당자나 관리자만 바꿀 수 있어요")
        last = last_status_change(conn, task_id)
        if task.version != expected_version or task.status != "COMPLETED" or last is None:
            raise TaskError("완료한 뒤에 업무가 바뀌어서 되돌릴 수 없어요")
        return update_task(
            conn, task_id, {"status": last["old_value"]}, actor=actor, now=now, _undo=True
        )


def update_event(
    conn: sqlite3.Connection,
    event_id: int,
    changes: dict,
    *,
    actor: Actor,
    now: datetime,
    expected_version: int | None = None,
    proposal_id: int | None = None,
) -> Event:
    """일정 변경은 관리자만 한다(담당자 개념이 없다)."""
    if actor.type == "ai":
        raise PermissionDenied("AI는 일정을 직접 바꿀 수 없어요")
    if actor.type == "user" and not actor.is_admin:
        raise PermissionDenied("일정은 관리자만 바꿀 수 있어요")
    values = _normalize_changes("event", changes)
    with transaction(conn):
        event = get_event(conn, event_id, include_hidden=actor.type == "system")
        if event is None:
            raise TaskError(f"일정 #{event_id}을(를) 찾을 수 없어요")
        if expected_version is not None and event.version != expected_version:
            raise TaskError("그사이 일정이 바뀌었어요")
        current = {
            "title": event.title,
            "description": event.description,
            "status": event.status,
            "start_date": event.start_date,
            "start_time": event.start_time,
        }
        diff = {k: v for k, v in values.items() if current[k] != v}
        if not diff:
            return event
        if "status" in diff:
            _check_transition("event", event.status, diff["status"])
        for key, new in diff.items():
            conn.execute(f"UPDATE events SET {key} = ? WHERE id = ?", (new, event_id))
            _log(conn, "event", event_id, "update", actor, now, key, current[key], new, proposal_id)
        manual = event.manual_fields
        if actor.type == "user":
            manual = sorted(set(manual) | set(diff))
        conn.execute(
            "UPDATE events SET version = version + 1, updated_at = ?, manual_fields = ?"
            " WHERE id = ?",
            (iso(now), json.dumps(manual), event_id),
        )
        updated = get_event(conn, event_id, include_hidden=True)
    assert updated is not None
    return updated


# --- 제안 -------------------------------------------------------------------------


class Decision(StrEnum):
    APPLIED = "APPLIED"
    REJECTED = "REJECTED"
    STALE = "STALE"
    ALREADY_DECIDED = "ALREADY_DECIDED"
    NOT_FOUND = "NOT_FOUND"
    INVALID = "INVALID"


@dataclass
class Proposal:
    id: int
    item_type: str
    kind: str
    target_id: int | None
    target_version: int | None
    proposed: dict
    reason: str
    status: str
    created_at: str
    source_message_ids: list[str]
    result_note: str | None = None


def _proposal_from_row(conn: sqlite3.Connection, row: sqlite3.Row) -> Proposal:
    sources = [
        r[0]
        for r in conn.execute(
            "SELECT message_id FROM proposal_sources WHERE proposal_id = ?"
            " ORDER BY CAST(message_id AS INTEGER)",
            (row["id"],),
        )
    ]
    return Proposal(
        id=row["id"],
        item_type=row["item_type"],
        kind=row["kind"],
        target_id=row["target_id"],
        target_version=row["target_version"],
        proposed=json.loads(row["proposed"]),
        reason=row["reason"],
        status=row["status"],
        created_at=row["created_at"],
        source_message_ids=sources,
        result_note=row["result_note"],
    )


def _proposal_visible_clause(alias: str = "p") -> str:
    return (
        f"(NOT EXISTS (SELECT 1 FROM proposal_sources s WHERE s.proposal_id = {alias}.id)"
        f" OR EXISTS (SELECT 1 FROM proposal_sources s JOIN messages m ON m.id = s.message_id"
        f" JOIN sources c ON c.id = m.top_channel_id WHERE s.proposal_id = {alias}.id"
        f" AND c.state = 'ACTIVE'))"
    )


def create_proposal(
    conn: sqlite3.Connection,
    *,
    item_type: str,
    kind: str,
    proposed: dict,
    source_message_ids: list[str],
    dedupe_key: str,
    now: datetime,
    target_id: int | None = None,
    reason: str = "",
) -> int | None:
    """제안을 저장한다. 같은 `dedupe_key`가 있으면 None. 대상 버전은 지금 값으로 기록한다."""
    with transaction(conn):
        target_version = None
        if kind == "update":
            table = "tasks" if item_type == "task" else "events"
            row = conn.execute(f"SELECT version FROM {table} WHERE id = ?", (target_id,)).fetchone()
            if row is None:
                raise TaskError("제안 대상이 없어요")
            target_version = row[0]
        cur = conn.execute(
            "INSERT OR IGNORE INTO proposals (item_type, kind, target_id, target_version,"
            " proposed, reason, status, dedupe_key, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)",
            (
                item_type,
                kind,
                target_id,
                target_version,
                json.dumps(proposed, ensure_ascii=False),
                reason[:300],
                dedupe_key,
                iso(now),
            ),
        )
        if cur.rowcount == 0:
            return None
        pid = cur.lastrowid
        conn.executemany(
            "INSERT OR IGNORE INTO proposal_sources (proposal_id, message_id) VALUES (?, ?)",
            [(pid, str(m)) for m in source_message_ids],
        )
    return pid


def get_proposal(conn: sqlite3.Connection, proposal_id: int) -> Proposal | None:
    row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    return _proposal_from_row(conn, row) if row else None


def pending_proposals(conn: sqlite3.Connection) -> list[Proposal]:
    sql = (
        "SELECT * FROM proposals p WHERE p.status = 'PENDING' AND "
        + _proposal_visible_clause()
        + " ORDER BY p.id"
    )
    return [_proposal_from_row(conn, r) for r in conn.execute(sql)]


def pending_proposal_count(conn: sqlite3.Connection) -> int:
    sql = "SELECT COUNT(*) FROM proposals p WHERE p.status = 'PENDING' AND "
    return conn.execute(sql + _proposal_visible_clause()).fetchone()[0]


def _finish(conn, pid: int, status: str, actor: Actor, now: datetime, note=None, item=None) -> bool:
    cur = conn.execute(
        "UPDATE proposals SET status = ?, decided_at = ?, decided_by = ?, result_note = ?,"
        " result_item_id = ? WHERE id = ? AND status = 'PENDING'",
        (status, iso(now), actor.id, note, item, pid),
    )
    return cur.rowcount == 1


def decide_proposal(
    conn: sqlite3.Connection, proposal_id: int, *, approve: bool, actor: Actor, now: datetime
) -> tuple[Decision, str]:
    """관리자가 제안을 승인/반려한다. 결과와 사용자에게 보여 줄 짧은 설명을 돌려준다.

    같은 트랜잭션 안에서 상태가 PENDING인지 확인하고 조건부 UPDATE로 끝내므로 두 번 눌러도 한 번만
    반영된다. 승인 시 대상의 버전이 제안 때와 다르면 덮어쓰지 않고 STALE로 끝낸다.
    """
    if not (actor.type == "user" and actor.is_admin):
        raise PermissionDenied("검토는 관리자만 할 수 있어요")
    with transaction(conn):
        p = get_proposal(conn, proposal_id)
        if p is None:
            return Decision.NOT_FOUND, "제안을 찾을 수 없어요"
        if p.status != "PENDING":
            return Decision.ALREADY_DECIDED, f"이미 처리된 제안이에요 ({p.status})"
        if not approve:
            _finish(conn, p.id, "REJECTED", actor, now)
            return Decision.REJECTED, "반려했어요"

        if p.kind == "update":
            table = "tasks" if p.item_type == "task" else "events"
            row = conn.execute(f"SELECT version FROM {table} WHERE id = ?", (p.target_id,))
            current = row.fetchone()
            if current is None:
                _finish(conn, p.id, "STALE", actor, now, "대상이 없어짐")
                return Decision.STALE, "대상이 없어져 적용하지 않았어요"
            if current[0] != p.target_version:
                _finish(conn, p.id, "STALE", actor, now, "검토 중 대상이 바뀜")
                return Decision.STALE, "검토하는 동안 대상이 바뀌어서 적용하지 않았어요"
        try:
            # 승인한 관리자 이름으로 반영한다. 승인한 값은 사람이 확정한 값으로 보호된다.
            item_id = _apply_proposal(conn, p, actor, now)
        except TaskError as exc:
            _finish(conn, p.id, "REJECTED", actor, now, f"적용 불가: {exc}")
            return Decision.INVALID, f"적용할 수 없어 반려했어요: {exc}"
        _finish(conn, p.id, "APPROVED", actor, now, item=item_id)
        return Decision.APPLIED, "승인해서 반영했어요"


def _apply_proposal(conn: sqlite3.Connection, p: Proposal, actor: Actor, now: datetime) -> int:
    v = p.proposed
    if p.kind == "create" and p.item_type == "task":
        task_id = create_task(
            conn,
            title=v["title"],
            description=v.get("description", ""),
            due_date=v.get("due_date"),
            assignees=[tuple(a) for a in v.get("assignees", [])],
            source_message_ids=p.source_message_ids,
            actor=actor,
            now=now,
            proposal_id=p.id,
        )
        assert task_id is not None
        return task_id
    if p.kind == "create":
        event_id = create_event(
            conn,
            title=v["title"],
            description=v.get("description", ""),
            start_date=v["start_date"],
            start_time=v.get("start_time"),
            source_message_ids=p.source_message_ids,
            actor=actor,
            now=now,
            proposal_id=p.id,
        )
        assert event_id is not None
        return event_id

    assert p.target_id is not None
    changes = dict(v)
    if "assignees" in changes:
        changes["assignees"] = [tuple(a) for a in changes["assignees"]]
    if p.item_type == "task":
        update_task(
            conn,
            p.target_id,
            changes,
            actor=actor,
            now=now,
            expected_version=p.target_version,
            proposal_id=p.id,
        )
        _add_sources(conn, "task", p.target_id, p.source_message_ids)
    else:
        update_event(
            conn,
            p.target_id,
            changes,
            actor=actor,
            now=now,
            expected_version=p.target_version,
            proposal_id=p.id,
        )
        _add_sources(conn, "event", p.target_id, p.source_message_ids)
    return p.target_id
