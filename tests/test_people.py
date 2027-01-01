"""이름 맞추기와 부서 규칙. 이름, 역할, 채널은 모두 가상이다."""

from __future__ import annotations

import json

import pytest

from bongpal import items, people
from bongpal.guild import RoleInfo
from bongpal.items import Actor
from tests.fakes import ch, person, resolution

MEMBERS = {
    "1": "1101 이도윤",
    "2": "1102 박하린",
    "3": "2103 최지아",
    "4": "2104김민재",
    "5": "3105 남궁민재",
    "6": "3106 정솔",
}


@pytest.mark.parametrize(
    ("spoken", "expected"),
    [
        ("이도윤", "1"),
        ("도윤", "1"),
        ("도윤아", "1"),
        ("도윤이", "1"),
        ("도윤이형", "1"),
        ("이도윤님", "1"),
        ("@하린님", "2"),
        ("하린 선배님", "2"),
        ("지아", "3"),  # "아"로 끝나는 이름
        ("지아야", "3"),
        ("김민재", "4"),
        ("남궁민재", "5"),
        ("민재야", None),  # 두 명이 맞는다
        ("정솔", "6"),
        ("솔", None),  # 한 글자로는 찾지 않는다
        ("솔아", None),
        ("도윤쌤", None),
        ("하린 선생님", None),
        ("서연", None),
        ("", None),
    ],
)
def test_match_name(spoken, expected) -> None:
    assert people.match_name(MEMBERS, spoken) == expected


def test_real_name_and_called_in() -> None:
    assert people.real_name("1101 이도윤") == "이도윤" == people.real_name("10기 이도윤")
    assert people.real_name("guest") == "guest"
    assert people.is_called_in("도윤아 이거 해와", "도윤")
    assert not people.is_called_in("도윤 쌤께 전달", "도윤")
    assert not people.is_called_in("다른 말", "도윤") and not people.is_called_in("말", "")


def _roles() -> list[RoleInfo]:
    return [
        RoleInfo("10", "홍보부"),
        RoleInfo("11", "기획부"),
        RoleInfo("12", "야외기획부"),
        RoleInfo("20", "의장단"),
        RoleInfo("21", "1-1"),
        RoleInfo("22", "간부"),
        RoleInfo("23", "봇관리부", managed=True),
        RoleInfo("24", "총괄부"),
    ]


def test_detect_departments_skips_positions_bots_and_general_roles() -> None:
    found = people.detect_departments(_roles(), admin_ids=["24"])
    assert [r.id for r in found] == ["10", "11", "12"]
    names = {r.id: r.name for r in found}
    assert people.match_channel("📣ㅣ홍보부", names) == "10"
    assert people.match_channel("야외기획부-회의", names) == "12"  # 더 긴 이름이 맞는다
    assert people.match_channel("잡담", names) is None


CHANNELS = [
    ch("out", "briefing"),
    ch("cat", "기획부 방", 4),
    ch("pr", "📣ㅣ홍보부"),
    ch("plan", "회의", parent_id="cat"),
    ch("pub", "잡담"),
]


@pytest.fixture
def dept(db, now):
    res = resolution(CHANNELS)
    res.roles = _roles()
    people.sync_departments(db, res, now)
    for top in ("pr", "plan", "pub"):
        db.execute(
            "INSERT INTO messages (id, source_id, top_channel_id, author_id, author_name, content,"
            " created_at) VALUES (?, ?, ?, 'u', 'n', 'c', 'x')",
            (f"m-{top}", top, top),
        )
        db.execute(
            "INSERT INTO sources (id, top_channel_id, kind, name, state, updated_at)"
            " VALUES (?, ?, 'text', ?, 'ACTIVE', 'x')",
            (top, top, top),
        )
    for uid, roles in (("a", ["10", "20"]), ("b", ["10", "11"]), ("c", ["20"])):
        people.upsert_member(db, uid, f"1101 사람{uid}", roles, now)
    db.commit()
    return db


@pytest.mark.parametrize(
    ("assignees", "sources", "expected"),
    [
        (["a"], ["m-plan"], "10"),  # 담당자의 부서가 채널보다 먼저다
        (["b"], ["m-plan"], "11"),  # 부서 역할이 여러 개면 채널과 맞는 것
        (["b"], ["m-pub"], None),
        (["c"], ["m-pr"], None),  # 부서 역할이 없는 담당자
        (["a", "b"], ["m-pr"], "10"),
        ([], ["m-pr"], "10"),
        ([], ["m-plan"], "11"),  # 카테고리 이름으로 연결된 채널
        ([], ["m-pr", "m-plan"], None),
        ([], ["m-pub"], None),
        ([], [], None),
    ],
)
def test_department_rules(dept, assignees, sources, expected) -> None:
    assert people.resolve_department(dept, assignees, sources) == expected


def test_department_follows_assignee_unless_person_set_it(dept, now) -> None:
    user = Actor("user", "a", is_member=True)
    i = items.create(dept, title="x", source_message_ids=["m-plan"], actor=Actor.ai(), now=now)
    assert items.get(dept, i).department == "11"
    assert items.update(dept, i, {"assignees": [("a", "n")]}, actor=user, now=now).department == (
        "10"
    )
    assert items.history(dept, i)[0]["actor_type"] == "system"  # 자동으로 바뀐 것도 기록
    items.update(dept, i, {"department": "12"}, actor=user, now=now)
    assert items.update(dept, i, {"assignees": []}, actor=user, now=now).department == "12"
    people.set_department(dept, "12", "야외기획부", False)
    items.refresh_departments(dept, now, only_empty=False)
    assert items.get(dept, i).department == "12"  # 사람이 정한 것은 두고
    assert people.departments(dept, include_removed=True)["12"]  # 이름도 남는다


def test_members_keep_only_council_nickname_and_roles(db, now) -> None:
    res = resolution(CHANNELS, member_role="운영진")
    raw = [
        person("1", "1101 이도윤", ["r-member"]),
        person("2", "1102 박하린", ["r-admin"]),
        person("3", "손님", []),
        person("4", "음악봇", ["r-member"], bot=True),
    ]
    assert people.save_members(db, raw, res, now) == 2
    assert people.members(db) == {"1": "1101 이도윤", "2": "1102 박하린"}
    people.save_members(db, raw[:1], res, now)  # 나간 사람은 지운다
    row = dict(db.execute("SELECT * FROM members").fetchone())
    assert set(row) == {"user_id", "name", "roles", "updated_at"}
    assert json.loads(row["roles"]) == ["r-member"]
