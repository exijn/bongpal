"""일정. 업무와 행사를 구분하지 않고 하나로 다룬다.

- 상태는 시작 전(TODO), 진행 중(DOING), 진행 완료(DONE)다. "일정 아님"과 예전에 취소한 것은 지우지
  않고 `hidden`으로 숨긴다.
- 모든 변경은 `change_log`에 누가(ai/user/system), 언제, 어떤 항목을, 무엇에서 무엇으로 바꿨는지
  남는다.
- AI는 이미 있는 일정을 직접 바꾸지 못한다. 바꾸자는 제안(`proposals`)만 만들고 관리자가 승인한다.
  예외는 비어 있는 담당자를 한 번 채우는 `fill_assignees`뿐이다.
- 사람이 바꾼 항목은 `manual_fields`에 남고 AI와 자동 계산이 덮어쓰지 않는다.
- 동시에 고쳐도 잃지 않게 항목(field) 단위로 견준다. 화면을 열 때의 마지막 변경 기록 번호(`base`)를
  갖고 있다가, 그 뒤에 같은 항목이 다른 값으로 바뀌었으면 덮어쓰지 않고 `Conflict`를 낸다.
- 근거 메시지가 있고 그 근거가 모두 제외된 채널에서 나왔으면 보이지 않는다.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime
from difflib import SequenceMatcher
from enum import StrEnum

from bongpal import people
from bongpal.db import transaction
from bongpal.timeutil import iso

STATUSES = ("TODO", "DOING", "DONE")
OPEN = ("TODO", "DOING")
NOT_ITEM = "NOT_ITEM"
CANCELLED = "CANCELLED"
FIELDS = ("title", "date", "time", "assignees", "department", "status", "hidden")
MAX_TITLE = 200
MAX_ASSIGNEES = 10


class ItemError(Exception):
    """사용자에게 그대로 보여 줄 수 있는 짧은 한국어 오류."""


class PermissionDenied(ItemError):
    pass


class Conflict(ItemError):
    """화면을 연 뒤 같은 항목을 다른 사람이 바꿨다."""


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
class Item:
    id: int
    title: str
    status: str
    date: str | None
    time: str | None
    department: str | None
    hidden: str | None
    origin: str
    manual_fields: list[str]
    assignees: list[tuple[str, str]] = field(default_factory=list)  # (사용자 ID, 닉네임)
    source_message_ids: list[str] = field(default_factory=list)
    created_at: str = ""

    @property
    def is_open(self) -> bool:
        return self.hidden is None and self.status in OPEN


# --- 값 검증 ----------------------------------------------------------------------


def validate_date(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        raise ItemError(f"날짜 형식이 잘못됐어요: {value!r} (YYYY-MM-DD)") from None


def validate_time(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        hh, mm = value.split(":")
        h, m = int(hh), int(mm)
    except (AttributeError, ValueError):
        raise ItemError(f"시각 형식이 잘못됐어요: {value!r} (HH:MM)") from None
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ItemError(f"시각 형식이 잘못됐어요: {value!r} (HH:MM)")
    return f"{h:02d}:{m:02d}"


def _clean(changes: dict) -> dict:
    out: dict = {}
    for key, value in changes.items():
        if key == "title":
            text = " ".join(value.split()) if isinstance(value, str) else ""
            if not text:
                raise ItemError("제목이 비어 있어요")
            out[key] = text[:MAX_TITLE]
        elif key == "date":
            out[key] = validate_date(value)
        elif key == "time":
            out[key] = validate_time(value)
        elif key == "status":
            if value not in STATUSES:
                raise ItemError(f"알 수 없는 상태: {value}")
            out[key] = value
        elif key == "hidden":
            if value not in (None, NOT_ITEM, CANCELLED):
                raise ItemError(f"알 수 없는 값: {value}")
            out[key] = value
        elif key == "department":
            out[key] = str(value) if value else None
        elif key == "assignees":
            seen = {str(p[0]): str(p[1]) for p in value or []}
            if len(seen) > MAX_ASSIGNEES:
                raise ItemError(f"담당자는 {MAX_ASSIGNEES}명까지예요")
            out[key] = list(seen.items())
        else:
            raise ItemError(f"바꿀 수 없는 항목: {key}")
    return out


def _same(key: str, a, b) -> bool:
    if key == "assignees":
        return {p[0] for p in a or []} == {p[0] for p in b or []}
    return a == b


# --- 조회 -------------------------------------------------------------------------

# 근거가 없거나, 수집 중인 채널의 근거가 하나라도 있으면 보인다.
_VISIBLE = (
    "(NOT EXISTS (SELECT 1 FROM item_sources s WHERE s.item_id = i.id)"
    " OR EXISTS (SELECT 1 FROM item_sources s JOIN messages m ON m.id = s.message_id"
    " JOIN sources c ON c.id = m.top_channel_id WHERE s.item_id = i.id AND c.state = 'ACTIVE'))"
)
_ORDER = " ORDER BY i.date IS NULL, i.date, i.time IS NULL, i.time, i.id"


def _from_row(conn: sqlite3.Connection, row: sqlite3.Row) -> Item:
    return Item(
        id=row["id"],
        title=row["title"],
        status=row["status"],
        date=row["date"],
        time=row["time"],
        department=row["department"],
        hidden=row["hidden"],
        origin=row["origin"],
        manual_fields=json.loads(row["manual_fields"]),
        assignees=[
            (r[0], r[1])
            for r in conn.execute(
                "SELECT user_id, display_name FROM item_assignees WHERE item_id = ? ORDER BY rowid",
                (row["id"],),
            )
        ],
        source_message_ids=[
            r[0]
            for r in conn.execute(
                "SELECT message_id FROM item_sources WHERE item_id = ?"
                " ORDER BY CAST(message_id AS INTEGER)",
                (row["id"],),
            )
        ],
        created_at=row["created_at"],
    )


def get(conn: sqlite3.Connection, item_id: int, any_channel: bool = False) -> Item | None:
    """숨긴 일정도 돌려준다. 근거가 모두 제외된 채널이면 None(`any_channel`이면 그래도 돌려준다)."""
    sql = "SELECT * FROM items i WHERE i.id = ?" + ("" if any_channel else f" AND {_VISIBLE}")
    row = conn.execute(sql, (item_id,)).fetchone()
    return _from_row(conn, row) if row else None


def list_items(
    conn: sqlite3.Connection,
    statuses: tuple[str, ...] = OPEN,
    *,
    hidden: str | None = None,
    assignee_id: str | None = None,
) -> list[Item]:
    """날짜순. 날짜 없는 것은 맨 뒤."""
    sql = f"SELECT * FROM items i WHERE {_VISIBLE} AND i.hidden IS ?"
    sql += f" AND i.status IN ({','.join('?' * len(statuses))})"
    args: list = [hidden, *statuses]
    if assignee_id is not None:
        sql += " AND EXISTS (SELECT 1 FROM item_assignees a WHERE a.item_id = i.id"
        sql += " AND a.user_id = ?)"
        args.append(assignee_id)
    return [_from_row(conn, r) for r in conn.execute(sql + _ORDER, args)]


def history(conn: sqlite3.Connection, item_id: int) -> list[sqlite3.Row]:
    """새 것부터."""
    return conn.execute(
        "SELECT * FROM change_log WHERE item_id = ? ORDER BY id DESC", (item_id,)
    ).fetchall()


def recent_changes(conn: sqlite3.Connection, limit: int, offset: int = 0) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT l.*, i.title, i.hidden FROM change_log l JOIN items i ON i.id = l.item_id"
        f" WHERE {_VISIBLE} ORDER BY l.id DESC LIMIT ? OFFSET ?",
        (limit, offset),
    ).fetchall()


def last_log_id(conn: sqlite3.Connection, item_id: int) -> int:
    row = conn.execute("SELECT MAX(id) FROM change_log WHERE item_id = ?", (item_id,)).fetchone()
    return row[0] or 0


def _changed_since(conn: sqlite3.Connection, item_id: int, key: str, base: int):
    """`base` 뒤에 그 항목을 처음 바꾼 기록."""
    return conn.execute(
        "SELECT * FROM change_log WHERE item_id = ? AND field = ? AND id > ? ORDER BY id LIMIT 1",
        (item_id, key, base),
    ).fetchone()


def decode(key: str, value: str | None):
    """change_log에 적힌 값을 원래 모양으로."""
    if key == "assignees":
        return [(str(p[0]), str(p[1])) for p in json.loads(value or "[]")]
    return value


def value_at(conn: sqlite3.Connection, item: Item, key: str, base: int):
    """화면을 열었을 때(`base`) 그 항목의 값."""
    row = _changed_since(conn, item.id, key, base)
    return decode(key, row["old_value"]) if row else getattr(item, key)


# --- 변경 -------------------------------------------------------------------------


def _log(conn, item_id, action, actor: Actor, now, key=None, old=None, new=None, proposal_id=None):
    def enc(v):
        return v if v is None or isinstance(v, str) else json.dumps(v, ensure_ascii=False)

    conn.execute(
        "INSERT INTO change_log (item_id, action, field, old_value, new_value, actor_type,"
        " actor_id, proposal_id, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (item_id, action, key, enc(old), enc(new), actor.type, actor.id, proposal_id, iso(now)),
    )


def _require_member(actor: Actor) -> None:
    if actor.type == "user" and not (actor.is_member or actor.is_admin):
        raise PermissionDenied("학생회 구성원만 쓸 수 있어요")


def add_sources(conn: sqlite3.Connection, item_id: int, message_ids: list[str]) -> None:
    conn.executemany(
        "INSERT OR IGNORE INTO item_sources (item_id, message_id) VALUES (?, ?)",
        [(item_id, str(m)) for m in message_ids],
    )


def _set_assignees(conn, item_id: int, assignees: list[tuple[str, str]]) -> None:
    conn.execute("DELETE FROM item_assignees WHERE item_id = ?", (item_id,))
    conn.executemany(
        "INSERT INTO item_assignees (item_id, user_id, display_name) VALUES (?, ?, ?)",
        [(item_id, uid, name) for uid, name in assignees],
    )


def create(
    conn: sqlite3.Connection,
    *,
    title: str,
    actor: Actor,
    now: datetime,
    date: str | None = None,
    time: str | None = None,
    assignees: list[tuple[str, str]] | None = None,
    source_message_ids: list[str] | None = None,
    dedupe_key: str | None = None,
    proposal_id: int | None = None,
) -> int | None:
    """일정을 만들고 부서를 정한다. `dedupe_key`가 이미 있으면 만들지 않고 None."""
    _require_member(actor)
    values = _clean({"title": title, "date": date, "time": time, "assignees": assignees or []})
    if values["date"] is None:
        values["time"] = None
    sources = [str(m) for m in source_message_ids or []]
    origin = "AI" if actor.type == "ai" or proposal_id is not None else "MANUAL"
    # 사람이 적었거나 승인한 값은 사람이 확정한 값이다. 비워 둔 것은 나중에 채울 수 있다.
    manual = [] if actor.type == "ai" else sorted(k for k, v in values.items() if v)
    with transaction(conn):
        department = people.resolve_department(conn, [a[0] for a in values["assignees"]], sources)
        cur = conn.execute(
            "INSERT OR IGNORE INTO items (title, date, time, department, origin, created_by,"
            " manual_fields, dedupe_key, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                values["title"],
                values["date"],
                values["time"],
                department,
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
        item_id = cur.lastrowid
        _set_assignees(conn, item_id, values["assignees"])
        add_sources(conn, item_id, sources)
        _log(
            conn,
            item_id,
            "create",
            actor,
            now,
            new={**values, "department": department},
            proposal_id=proposal_id,
        )
    return item_id


def update(
    conn: sqlite3.Connection,
    item_id: int,
    changes: dict,
    *,
    actor: Actor,
    now: datetime,
    base: int | None = None,
    proposal_id: int | None = None,
) -> Item:
    """바뀌는 항목만 바꾼다. 담당자가 바뀌면 사람이 정하지 않은 부서도 다시 정한다."""
    if actor.type == "ai":
        raise PermissionDenied("AI는 일정을 직접 바꿀 수 없어요")
    _require_member(actor)
    return _update(conn, item_id, changes, actor, now, base, proposal_id)


def _update(conn, item_id, changes, actor, now, base=None, proposal_id=None) -> Item:
    values = _clean(changes)
    with transaction(conn):
        item = get(conn, item_id, any_channel=actor.type == "system")
        if item is None:
            raise ItemError("일정을 찾을 수 없어요")
        if values.get("date", item.date) is None and (item.time or values.get("time")):
            values["time"] = None  # 날짜 없이 시각만 남기지 않는다
        diff = {k: v for k, v in values.items() if not _same(k, getattr(item, k), v)}
        if base is not None:
            late = [k for k in diff if _changed_since(conn, item_id, k, base)]
            if late:
                raise Conflict("그사이 다른 사람이 바꿔서 덮어쓰지 않았어요. 지금 값을 봐 주세요.")
        if not diff:
            return item
        for key, new in diff.items():
            if key == "assignees":
                _set_assignees(conn, item_id, new)
            else:
                conn.execute(f"UPDATE items SET {key} = ? WHERE id = ?", (new, item_id))
            _log(conn, item_id, "update", actor, now, key, getattr(item, key), new, proposal_id)
        manual = set(item.manual_fields)
        if actor.type == "user":
            manual |= set(diff)
        conn.execute(
            "UPDATE items SET updated_at = ?, manual_fields = ? WHERE id = ?",
            (iso(now), json.dumps(sorted(manual)), item_id),
        )
        if "assignees" in diff and "department" not in diff and "department" not in manual:
            _auto_department(conn, item_id, now)
        updated = get(conn, item_id, any_channel=True)
    assert updated is not None
    return updated


def _auto_department(conn, item_id: int, now: datetime, only_empty: bool = False) -> bool:
    item = get(conn, item_id, any_channel=True)
    if item is None or "department" in item.manual_fields or (only_empty and item.department):
        return False
    found = people.resolve_department(
        conn, [uid for uid, _ in item.assignees], item.source_message_ids
    )
    if found == item.department:
        return False
    _update(conn, item_id, {"department": found}, Actor.system(), now)
    return True


def refresh_departments(
    conn: sqlite3.Connection, now: datetime, only_empty: bool = True
) -> list[int]:
    """열린 일정의 부서를 다시 정한다. 사람이 정한 부서는 그대로 둔다. 바뀐 일정 번호를 돌려준다."""
    with transaction(conn):
        return [i.id for i in list_items(conn) if _auto_department(conn, i.id, now, only_empty)]


def fill_assignees(
    conn: sqlite3.Connection, item_id: int, assignees: list[tuple[str, str]], now: datetime
) -> bool:
    """비어 있는 담당자만 AI가 찾은 사람으로 채운다."""
    with transaction(conn):
        item = get(conn, item_id)
        if item is None or not item.is_open or item.assignees or not assignees:
            return False
        if "assignees" in item.manual_fields:
            return False
        _update(conn, item_id, {"assignees": assignees}, Actor.ai(), now)
    return True


# --- 되돌리기 ---------------------------------------------------------------------


def revertible(conn: sqlite3.Connection, item_id: int) -> list[sqlite3.Row]:
    """되돌릴 수 있는 기록: 항목마다 마지막 변경. 그 뒤로 그 항목이 바뀌지 않은 것만 해당한다."""
    return conn.execute(
        "SELECT * FROM change_log WHERE id IN (SELECT MAX(id) FROM change_log WHERE item_id = ?"
        f" AND action = 'update' AND field IN ({','.join('?' * len(FIELDS))}) GROUP BY field)"
        " ORDER BY id DESC",
        (item_id, *FIELDS),
    ).fetchall()


def undo(conn: sqlite3.Connection, log_id: int, *, actor: Actor, now: datetime) -> Item:
    """기록 하나를 되돌린다. 그 뒤로 같은 항목이 바뀌었으면 거절한다. 되돌린 것도 기록에 남는다."""
    _require_member(actor)
    with transaction(conn):
        row = conn.execute("SELECT * FROM change_log WHERE id = ?", (log_id,)).fetchone()
        if row is None or row["action"] != "update" or row["field"] not in FIELDS:
            raise ItemError("되돌릴 수 없는 기록이에요")
        if _changed_since(conn, row["item_id"], row["field"], log_id):
            raise Conflict("그 뒤에 다시 바뀌어서 되돌릴 수 없어요")
        return update(
            conn,
            row["item_id"],
            {row["field"]: decode(row["field"], row["old_value"])},
            actor=actor,
            now=now,
        )


# --- "일정 아님" -------------------------------------------------------------------


def _norm(title: str) -> str:
    return "".join(title.lower().split())


def already_known(conn: sqlite3.Connection, title: str, message_ids: list[str]) -> bool:
    """AI가 새로 만들려는 것이 이미 있거나 사람이 "일정 아님"으로 뺀 것인지.

    같은 근거의 같은 제목이면 이미 있는 것이다. "일정 아님"은 말을 조금 바꿔 다시 나오는 것도 막도록
    제목이 같거나, 같은 근거에서 나온 비슷한 제목이면 막는다.
    """
    wanted, sources = _norm(title), set(message_ids)
    marks = ",".join("?" * len(message_ids)) or "''"
    for row in conn.execute(
        "SELECT i.id, i.title, i.hidden, EXISTS (SELECT 1 FROM item_sources s WHERE"
        f" s.item_id = i.id AND s.message_id IN ({marks})) AS shared FROM items i",
        list(sources),
    ):
        have = _norm(row["title"])
        if row["hidden"] == NOT_ITEM:
            alike = SequenceMatcher(None, have, wanted).ratio() >= 0.7
            if have == wanted or (row["shared"] and alike):
                return True
        elif row["shared"] and have == wanted:
            return True
    return False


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
    kind: str
    target_id: int | None
    base_log_id: int
    proposed: dict
    reason: str
    status: str
    source_message_ids: list[str]
    result_note: str | None = None
    result_item_id: int | None = None


def _proposal_from_row(conn: sqlite3.Connection, row: sqlite3.Row) -> Proposal:
    return Proposal(
        id=row["id"],
        kind=row["kind"],
        target_id=row["target_id"],
        base_log_id=row["base_log_id"],
        proposed=json.loads(row["proposed"]),
        reason=row["reason"],
        status=row["status"],
        source_message_ids=[
            r[0]
            for r in conn.execute(
                "SELECT message_id FROM proposal_sources WHERE proposal_id = ?"
                " ORDER BY CAST(message_id AS INTEGER)",
                (row["id"],),
            )
        ],
        result_note=row["result_note"],
        result_item_id=row["result_item_id"],
    )


_PROPOSAL_PENDING = (
    "p.status = 'PENDING' AND (NOT EXISTS (SELECT 1 FROM proposal_sources s"
    " WHERE s.proposal_id = p.id) OR EXISTS (SELECT 1 FROM proposal_sources s"
    " JOIN messages m ON m.id = s.message_id JOIN sources c ON c.id = m.top_channel_id"
    " WHERE s.proposal_id = p.id AND c.state = 'ACTIVE'))"
)


def create_proposal(
    conn: sqlite3.Connection,
    *,
    kind: str,
    proposed: dict,
    source_message_ids: list[str],
    dedupe_key: str,
    now: datetime,
    target_id: int | None = None,
    reason: str = "",
) -> int | None:
    """제안을 저장한다. 같은 `dedupe_key`가 있으면 None."""
    with transaction(conn):
        base = last_log_id(conn, target_id) if target_id is not None else 0
        cur = conn.execute(
            "INSERT OR IGNORE INTO proposals (kind, target_id, base_log_id, proposed, reason,"
            " dedupe_key, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                kind,
                target_id,
                base,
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
    sql = f"SELECT * FROM proposals p WHERE {_PROPOSAL_PENDING} ORDER BY p.id"
    return [_proposal_from_row(conn, r) for r in conn.execute(sql)]


def pending_proposal_count(conn: sqlite3.Connection) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM proposals p WHERE {_PROPOSAL_PENDING}").fetchone()[0]


def _finish(conn, pid: int, status: str, actor: Actor, now: datetime, note=None, item=None) -> None:
    conn.execute(
        "UPDATE proposals SET status = ?, decided_at = ?, decided_by = ?, result_note = ?,"
        " result_item_id = ? WHERE id = ? AND status = 'PENDING'",
        (status, iso(now), actor.id, note, item, pid),
    )


def decide_proposal(
    conn: sqlite3.Connection, proposal_id: int, *, approve: bool, actor: Actor, now: datetime
) -> tuple[Decision, str]:
    """관리자가 승인하거나 반려한다. 두 번 눌러도 한 번만 반영한다.

    승인한 항목이 제안 뒤에 바뀌었으면 덮어쓰지 않고 STALE로 끝낸다.
    """
    if not (actor.type == "user" and actor.is_admin):
        raise PermissionDenied("검토는 관리자만 할 수 있어요")
    with transaction(conn):
        p = get_proposal(conn, proposal_id)
        if p is None:
            return Decision.NOT_FOUND, "제안을 찾을 수 없어요"
        if p.status != "PENDING":
            return Decision.ALREADY_DECIDED, "이미 처리된 제안이에요"
        if not approve:
            _finish(conn, p.id, "REJECTED", actor, now)
            return Decision.REJECTED, "반려했어요"
        v = dict(p.proposed)
        try:
            if p.kind == "create":
                item_id = create(
                    conn,
                    title=v.get("title", ""),
                    date=v.get("date"),
                    time=v.get("time"),
                    assignees=v.get("assignees"),
                    source_message_ids=p.source_message_ids,
                    actor=actor,
                    now=now,
                    proposal_id=p.id,
                )
            else:
                item_id = p.target_id
                target = get(conn, item_id)
                if target is None or target.hidden:
                    raise Conflict("대상 일정이 없어져서 적용하지 않았어요")
                update(conn, item_id, v, actor=actor, now=now, base=p.base_log_id, proposal_id=p.id)
                add_sources(conn, item_id, p.source_message_ids)
        except Conflict as exc:
            _finish(conn, p.id, "STALE", actor, now, str(exc))
            return Decision.STALE, str(exc)
        except ItemError as exc:
            _finish(conn, p.id, "REJECTED", actor, now, f"적용 불가: {exc}")
            return Decision.INVALID, f"적용할 수 없어 반려했어요: {exc}"
        _finish(conn, p.id, "APPROVED", actor, now, item=item_id)
        return Decision.APPLIED, "승인해서 반영했어요"
