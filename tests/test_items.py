"""일정의 변경, 동시 수정, 되돌리기, 제안."""

from __future__ import annotations

import pytest

from bongpal import items
from bongpal.items import Actor, Conflict, Decision, ItemError, PermissionDenied

ANN = Actor("user", "1", is_member=True)
BEN = Actor("user", "2", is_member=True)
ADMIN = Actor("user", "3", is_admin=True, is_member=True)


@pytest.fixture
def item(db, now) -> int:
    return items.create(
        db, title="포스터", date="2026-12-05", time="16:30", actor=Actor.ai(), now=now
    )


def test_any_member_can_edit_and_everything_is_logged(db, now, item) -> None:
    items.update(db, item, {"status": "DOING", "date": "2026-12-06"}, actor=BEN, now=now)
    got = items.get(db, item)
    assert (got.status, got.date, got.manual_fields) == ("DOING", "2026-12-06", ["date", "status"])
    rows = [(r["actor_id"], r["field"], r["old_value"], r["new_value"]) for r in
            items.history(db, item)[:2]]  # fmt: skip
    assert set(rows) == {
        ("2", "date", "2026-12-05", "2026-12-06"),
        ("2", "status", "TODO", "DOING"),
    }
    before = len(items.history(db, item))
    items.update(db, item, {"status": "DOING"}, actor=ANN, now=now)  # 같은 값은 기록하지 않는다
    assert len(items.history(db, item)) == before


@pytest.mark.parametrize("actor", [Actor("user", "9"), Actor.ai()])
def test_outsiders_and_ai_cannot_edit(db, now, item, actor) -> None:
    with pytest.raises(PermissionDenied):
        items.update(db, item, {"title": "x"}, actor=actor, now=now)
    with pytest.raises(PermissionDenied):
        items.decide_proposal(db, 1, approve=True, actor=ANN, now=now)


@pytest.mark.parametrize(
    "changes",
    [{"title": " "}, {"date": "2026-02-30"}, {"time": "25:00"}, {"status": "X"}, {"x": 1}],
)
def test_bad_values_change_nothing(db, now, item, changes) -> None:
    with pytest.raises(ItemError):
        items.update(db, item, changes, actor=ANN, now=now)
    assert len(items.history(db, item)) == 1


def test_clearing_date_clears_time(db, now, item) -> None:
    got = items.update(db, item, {"date": None}, actor=ANN, now=now)
    assert got.date is None and got.time is None
    assert items.update(db, item, {"time": "10:00"}, actor=ANN, now=now).time is None


def test_simultaneous_edits_keep_both_or_refuse(db, now, item) -> None:
    base = items.last_log_id(db, item)  # 두 사람이 같은 화면을 열었다
    items.update(db, item, {"title": "현수막"}, actor=ANN, now=now, base=base)
    items.update(db, item, {"date": "2026-12-07"}, actor=BEN, now=now, base=base)  # 다른 항목
    got = items.get(db, item)
    assert (got.title, got.date) == ("현수막", "2026-12-07")
    with pytest.raises(Conflict):
        items.update(db, item, {"title": "배너"}, actor=BEN, now=now, base=base)
    items.update(db, item, {"title": "현수막"}, actor=BEN, now=now, base=base)  # 같은 값은 괜찮다
    assert items.get(db, item).title == "현수막"


def test_undo_only_when_field_is_untouched_since(db, now, item) -> None:
    items.update(db, item, {"date": "2026-12-06"}, actor=ANN, now=now)
    first = items.last_log_id(db, item)
    items.update(db, item, {"title": "현수막"}, actor=BEN, now=now)  # 다른 항목은 상관없다
    assert {r["field"] for r in items.revertible(db, item)} == {"date", "title"}
    assert items.undo(db, first, actor=BEN, now=now).date == "2026-12-05"
    assert items.get(db, item).title == "현수막"
    assert items.history(db, item)[0]["actor_id"] == "2"  # 되돌린 것도 기록에 남는다
    with pytest.raises(Conflict):
        items.undo(db, first, actor=ANN, now=now)  # 두 번 누르기
    with pytest.raises(PermissionDenied):
        items.undo(db, first, actor=Actor("user", "9"), now=now)
    created = items.history(db, item)[-1]["id"]
    with pytest.raises(ItemError):
        items.undo(db, created, actor=ANN, now=now)


def test_undo_restores_people(db, now, item) -> None:
    items.update(db, item, {"assignees": [("1", "1101 이도윤")]}, actor=ANN, now=now)
    items.update(db, item, {"assignees": [("2", "1102 박하린")]}, actor=ANN, now=now)
    got = items.undo(db, items.last_log_id(db, item), actor=BEN, now=now)
    assert got.assignees == [("1", "1101 이도윤")]


def test_lists_are_by_date_with_undated_last(db, now, item) -> None:
    ai = Actor.ai()
    items.create(db, title="날짜 없음", actor=ai, now=now)
    items.create(db, title="같은 날 이른 시각", date="2026-12-05", time="09:00", actor=ai, now=now)
    gone = items.create(db, title="빠짐", date="2026-12-01", actor=ai, now=now)
    items.update(db, gone, {"hidden": "NOT_ITEM"}, actor=ANN, now=now)
    assert [i.title for i in items.list_items(db)] == ["같은 날 이른 시각", "포스터", "날짜 없음"]
    assert [i.title for i in items.list_items(db, hidden="NOT_ITEM")] == ["빠짐"]


def _propose(db, now, item, key="k", **proposed) -> int:
    return items.create_proposal(
        db, kind="update", target_id=item, proposed=proposed, source_message_ids=[],
        dedupe_key=key, now=now,
    )  # fmt: skip


def test_approval_is_field_level_and_once(db, now, item) -> None:
    pid = _propose(db, now, item, date="2026-12-09")
    items.update(db, item, {"title": "현수막"}, actor=ANN, now=now)  # 다른 항목이 바뀐 것은 괜찮다
    assert items.decide_proposal(db, pid, approve=True, actor=ADMIN, now=now)[0] == Decision.APPLIED
    assert items.get(db, item).date == "2026-12-09"
    assert "date" in items.get(db, item).manual_fields  # 승인한 값은 사람이 정한 값
    again = items.decide_proposal(db, pid, approve=True, actor=ADMIN, now=now)
    assert again[0] == Decision.ALREADY_DECIDED

    stale = _propose(db, now, item, "k2", date="2026-12-10")
    items.update(db, item, {"date": "2026-12-11"}, actor=ANN, now=now)
    got = items.decide_proposal(db, stale, approve=True, actor=ADMIN, now=now)
    assert got[0] == Decision.STALE and items.get(db, item).date == "2026-12-11"

    gone = _propose(db, now, item, "k3", status="DONE")
    items.update(db, item, {"hidden": "NOT_ITEM"}, actor=ANN, now=now)
    assert items.decide_proposal(db, gone, approve=True, actor=ADMIN, now=now)[0] == Decision.STALE


def test_fill_only_touches_empty_assignees_nobody_edited(db, now, item) -> None:
    who = [("1", "1101 이도윤")]
    assert items.fill_assignees(db, item, who, now)
    assert items.history(db, item)[0]["actor_type"] == "ai"
    assert not items.fill_assignees(db, item, [("2", "n")], now)
    items.update(db, item, {"assignees": []}, actor=ANN, now=now)  # 사람이 일부러 비웠다
    assert not items.fill_assignees(db, item, who, now)
    assert items.get(db, item).assignees == []
