"""구성원 이름과 부서.

- 구성원은 학생회 사람(봇 제외)의 ID, 서버 닉네임, 역할만 저장한다.
- 닉네임은 "학번 + 이름"이다. 대화에 나온 이름은 전체 이름이나 성을 뺀 이름과 맞추고, 두 명 이상이
  맞으면 정하지 않는다.
- 부서 역할과 채널 연결은 DB에 둔다. 처음 한 번만 서버의 역할과 채널 이름으로 정하고, 그 뒤에는
  관리자가 `/department`로 고친다.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime

from bongpal.db import transaction
from bongpal.guild import ChannelInfo, ResolutionResult, RoleInfo
from bongpal.timeutil import iso

# --- 이름 -------------------------------------------------------------------------

COMPOUND_SURNAMES = ("남궁", "황보", "제갈", "선우", "독고", "사공", "서문", "동방")
# 이름 뒤에 붙는 말. 긴 것부터 떼어 본다.
SUFFIXES = (
    "선배님", "후배님", "선배", "후배", "님", "씨", "형", "누나", "언니", "오빠", "이랑", "랑",
    "아", "야", "이", "가", "는", "은", "도", "한테",
)  # fmt: skip
TEACHER_RE = re.compile(r"\s*(?:쌤|샘|선생)")


def real_name(nickname: str) -> str:
    """ "2101 가나다"에서 "가나다"만. 한글 이름이 없으면 닉네임 그대로."""
    found = re.search(r"[가-힣]{2,5}", nickname or "")
    return found[0] if found else (nickname or "").strip()


def _name_forms(nickname: str) -> set[str]:
    full = real_name(nickname)
    cut = 2 if len(full) >= 3 and full.startswith(COMPOUND_SURNAMES) else 1
    given = full[cut:]
    forms = {full}
    # 한 글자 이름은 아무 말에나 맞으므로 전체 이름으로만 찾는다.
    if len(given) >= 2:
        forms.add(given)
    if cut == 2 and len(full[1:]) >= 2:
        forms.add(full[1:])  # "남궁민"이 성 "남"일 수도 있다
    return forms


def _spoken_forms(text: str) -> set[str]:
    """부른 말에서 나올 수 있는 이름: 그대로, 그리고 붙은 말을 두 번까지 뗀 것."""
    forms = {text}
    for _ in range(2):
        for form in list(forms):
            for suffix in SUFFIXES:
                if form.endswith(suffix) and len(form) - len(suffix) >= 2:
                    forms.add(form[: -len(suffix)].strip())
    return forms


def match_name(members: dict[str, str], spoken: str) -> str | None:
    """부른 말과 맞는 구성원 ID. 아무도 없거나 두 명 이상이면 None."""
    text = "".join((spoken or "").split()).lstrip("@")
    if len(text) < 2 or TEACHER_RE.search(text):
        return None
    forms = _spoken_forms(text)
    hits = {uid for uid, nickname in members.items() if _name_forms(nickname) & forms}
    return hits.pop() if len(hits) == 1 else None


def is_called_in(content: str, spoken: str) -> bool:
    """본문에 그 말이 실제로 있고, 선생님을 부른 것이 아닌지."""
    text = (spoken or "").strip()
    if not text:
        return False
    ends = [m.end() for m in re.finditer(re.escape(text), content or "")]
    return any(not TEACHER_RE.match(content, end) for end in ends)


# --- 구성원 -----------------------------------------------------------------------


def is_council(roles: set[str], resolution: ResolutionResult) -> bool:
    if resolution.member_role_id is None:
        return False
    return (
        resolution.member_role_id == resolution.guild_id
        or resolution.member_role_id in roles
        or bool(roles & set(resolution.admin_role_ids))
    )


def upsert_member(
    conn: sqlite3.Connection, user_id: str, name: str, roles: list[str], now: datetime
) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO members (user_id, name, roles, updated_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(user_id) DO UPDATE SET name = excluded.name, roles = excluded.roles,"
            " updated_at = excluded.updated_at",
            (user_id, name, json.dumps(sorted(roles)), iso(now)),
        )
        conn.execute(
            "UPDATE item_assignees SET display_name = ? WHERE user_id = ?", (name, user_id)
        )


def save_members(
    conn: sqlite3.Connection, raw: list[dict], resolution: ResolutionResult, now: datetime
) -> int:
    """Discord 구성원 JSON으로 목록을 통째로 바꾼다. 봇과 학생회가 아닌 사람은 넣지 않는다."""
    keep = []
    with transaction(conn):
        for m in raw:
            user = m["user"]
            roles = {str(r) for r in m.get("roles", [])}
            if user.get("bot") or not is_council(roles, resolution):
                continue
            name = m.get("nick") or user.get("global_name") or user.get("username") or ""
            upsert_member(conn, str(user["id"]), name, sorted(roles), now)
            keep.append(str(user["id"]))
        marks = ",".join("?" * len(keep)) or "''"
        conn.execute(f"DELETE FROM members WHERE user_id NOT IN ({marks})", keep)
    return len(keep)


def members(conn: sqlite3.Connection) -> dict[str, str]:
    return {r["user_id"]: r["name"] for r in conn.execute("SELECT user_id, name FROM members")}


def known_user_ids(conn: sqlite3.Connection) -> list[str]:
    """대화와 일정에 나온 사람의 ID. 전체 목록을 못 받을 때 한 명씩 조회하는 데 쓴다."""
    ids = {r[0] for r in conn.execute("SELECT DISTINCT author_id FROM messages")}
    ids |= {r[0] for r in conn.execute("SELECT user_id FROM item_assignees")}
    ids |= {r[0] for r in conn.execute("SELECT user_id FROM members")}
    for (raw,) in conn.execute("SELECT DISTINCT mentions FROM messages WHERE mentions != '[]'"):
        ids |= {str(m["id"]) for m in json.loads(raw)}
    return sorted(ids)


# --- 부서 -------------------------------------------------------------------------

SEEDED_KEY = "departments_seeded"
DEPARTMENT_ENDINGS = ("부", "부서", "팀", "국")
NOT_DEPARTMENTS = ("간부", "일부", "임원", "관리팀", "운영팀")


def _plain(name: str) -> str:
    """이모지, 구분 기호, 공백을 뺀 이름."""
    return re.sub(r"[^가-힣a-z0-9]", "", name.lower())


def detect_departments(roles: list[RoleInfo], admin_ids: list[str]) -> list[RoleInfo]:
    """이름이 부서처럼 끝나는 역할. 봇 역할, 관리자 역할, 직책, 일반 역할은 뺀다."""
    return [
        r
        for r in roles
        if not r.managed
        and r.id not in admin_ids
        and _plain(r.name).endswith(DEPARTMENT_ENDINGS)
        and not _plain(r.name).endswith(NOT_DEPARTMENTS)
    ]


def match_channel(name: str, departments: dict[str, str]) -> str | None:
    """채널 이름에 들어 있는 부서. 여러 개면 가장 긴 이름 하나로 정해질 때만."""
    text = _plain(name)
    hits = [(len(_plain(n)), rid) for rid, n in departments.items() if _plain(n) in text]
    if not hits:
        return None
    longest = max(hits)[0]
    best = [rid for size, rid in hits if size == longest]
    return best[0] if len(best) == 1 else None


def departments(conn: sqlite3.Connection, include_removed: bool = False) -> dict[str, str]:
    sql = "SELECT role_id, name FROM departments"
    if not include_removed:
        sql += " WHERE active = 1"
    return {r["role_id"]: r["name"] for r in conn.execute(sql + " ORDER BY name")}


def _channel_map(channels: list[ChannelInfo], depts: dict[str, str]) -> dict[str, str]:
    """채널 이름이 부서와 맞으면 그 부서, 아니면 카테고리 이름이 맞는 부서."""
    by_id = {c.id: c for c in channels}
    out = {}
    for c in channels:
        found = match_channel(c.name, depts)
        if found is None and c.parent_id in by_id:
            found = match_channel(by_id[c.parent_id].name, depts)
        if found is not None:
            out[c.id] = found
    return out


def sync_departments(conn: sqlite3.Connection, resolution: ResolutionResult, now: datetime) -> None:
    """처음에는 부서를 찾아 저장하고, 그 뒤에는 이름과 사람이 정하지 않은 채널 연결만 맞춘다."""
    with transaction(conn):
        seeded = conn.execute("SELECT 1 FROM app_meta WHERE key = ?", (SEEDED_KEY,)).fetchone()
        if not seeded:
            for r in detect_departments(resolution.roles, resolution.admin_role_ids):
                conn.execute(
                    "INSERT OR IGNORE INTO departments (role_id, name) VALUES (?, ?)",
                    (r.id, r.name),
                )
            conn.execute("INSERT INTO app_meta (key, value) VALUES (?, ?)", (SEEDED_KEY, iso(now)))
        for r in resolution.roles:
            conn.execute("UPDATE departments SET name = ? WHERE role_id = ?", (r.name, r.id))
        conn.execute("DELETE FROM department_channels WHERE manual = 0")
        for channel_id, role_id in _channel_map(resolution.channels, departments(conn)).items():
            conn.execute(
                "INSERT OR IGNORE INTO department_channels (channel_id, role_id) VALUES (?, ?)",
                (channel_id, role_id),
            )


def set_department(conn: sqlite3.Connection, role_id: str, name: str, active: bool) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO departments (role_id, name, active) VALUES (?, ?, ?)"
            " ON CONFLICT(role_id) DO UPDATE SET name = excluded.name, active = excluded.active",
            (role_id, name, int(active)),
        )


def set_channel(conn: sqlite3.Connection, channel_id: str, role_id: str | None) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO department_channels (channel_id, role_id, manual) VALUES (?, ?, 1)"
            " ON CONFLICT(channel_id) DO UPDATE SET role_id = excluded.role_id, manual = 1",
            (channel_id, role_id),
        )


def channel_departments(conn: sqlite3.Connection) -> dict[str, str]:
    """채널 ID -> 부서(쓰고 있는 부서만)."""
    return {
        r[0]: r[1]
        for r in conn.execute(
            "SELECT c.channel_id, c.role_id FROM department_channels c"
            " JOIN departments d ON d.role_id = c.role_id WHERE d.active = 1"
        )
    }


def resolve_department(
    conn: sqlite3.Connection, assignee_ids: list[str], message_ids: list[str]
) -> str | None:
    """일정의 부서.

    담당자가 있으면 담당자의 부서 역할로 정한다. 여러 개면 대화가 나온 채널의 부서를 고르고, 그래도
    하나로 안 정해지면 미확인이다. 담당자가 없으면 대화가 나온 채널의 부서다.
    """
    active = set(departments(conn))
    mapped = channel_departments(conn)
    marks = ",".join("?" * len(message_ids)) or "''"
    tops = conn.execute(
        f"SELECT DISTINCT top_channel_id FROM messages WHERE id IN ({marks})", message_ids
    )
    from_channel = {mapped[r[0]] for r in tops if r[0] in mapped}
    if not assignee_ids:
        return from_channel.pop() if len(from_channel) == 1 else None

    each = []
    for uid in assignee_ids:
        row = conn.execute("SELECT roles FROM members WHERE user_id = ?", (uid,)).fetchone()
        each.append(set(json.loads(row[0])) & active if row else set())
    candidates = set().union(*each)
    if len(candidates) > 1:
        candidates &= from_channel
    return candidates.pop() if len(candidates) == 1 else None
