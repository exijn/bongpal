"""T4 업무와 일정 관리 테스트."""

from __future__ import annotations

from datetime import timedelta

import pytest

from bongpal import collector, tasks
from bongpal.tasks import Actor, Decision, PermissionDenied, TaskError

ADMIN = Actor("user", "u-admin", is_admin=True, is_member=True)
ALICE = Actor("user", "u-alice", is_member=True)
BOB = Actor("user", "u-bob", is_member=True)
OUTSIDER = Actor("user", "u-out")


def _add_message(db, mid: str, top: str, state: str = "ACTIVE") -> None:
    db.execute(
        "INSERT OR IGNORE INTO sources (id, top_channel_id, kind, name, state, updated_at)"
        " VALUES (?, ?, 'text', ?, ?, 'x')",
        (top, top, top, state),
    )
    db.execute(
        "INSERT INTO messages (id, source_id, top_channel_id, author_id, author_name, content,"
        " created_at) VALUES (?, ?, ?, 'u-alice', '가나다', '내용', '2026-11-30T00:00:00+00:00')",
        (mid, top, top),
    )
    db.commit()


def _task(db, now, **kw) -> int:
    params = {"title": "포스터 만들기", "actor": ALICE, "now": now}
    params.update(kw)
    task_id = tasks.create_task(db, **params)
    assert task_id is not None
    return task_id


def _snapshot(db) -> list:
    tables = ["tasks", "task_assignees", "events", "change_log", "proposals", "item_sources"]
    return [
        list(map(tuple, db.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall())) for t in tables
    ]


def test_create_task_records_history(db, now) -> None:
    tid = _task(db, now, due_date="2026-12-05", assignees=[("u-alice", "가나다")])
    task = tasks.get_task(db, tid)
    assert task.status == "PENDING" and task.version == 1 and task.origin == "MANUAL"
    log = tasks.history(db, "task", tid)
    assert [(r["action"], r["actor_type"], r["actor_id"]) for r in log] == [
        ("create", "user", "u-alice")
    ]


def test_outsider_cannot_create(db, now) -> None:
    with pytest.raises(PermissionDenied):
        tasks.create_task(db, title="x", actor=OUTSIDER, now=now)


def test_every_update_logs_who_when_what_and_bumps_version(db, now) -> None:
    tid = _task(db, now, assignees=[("u-alice", "가나다")])
    later = now + timedelta(hours=1)
    task = tasks.update_task(
        db, tid, {"status": "IN_PROGRESS", "due_date": "2026-12-10"}, actor=ALICE, now=later
    )
    assert task.version == 2
    updates = [r for r in tasks.history(db, "task", tid) if r["action"] == "update"]
    assert {(r["field"], r["old_value"], r["new_value"]) for r in updates} == {
        ("status", "PENDING", "IN_PROGRESS"),
        ("due_date", None, "2026-12-10"),
    }
    assert all(
        r["actor_id"] == "u-alice" and r["at"] == "2026-12-01T04:00:00+00:00" for r in updates
    )


@pytest.mark.parametrize(
    ("path", "bad"),
    [
        (["CANCELLED"], "COMPLETED"),
        (["COMPLETED"], "BLOCKED"),
        (["COMPLETED"], "CANCELLED"),
        ([], "DONE"),
    ],
)
def test_disallowed_transitions_are_rejected(db, now, path, bad) -> None:
    tid = _task(db, now)
    for status in path:
        tasks.update_task(db, tid, {"status": status}, actor=ADMIN, now=now)
    before = _snapshot(db)
    with pytest.raises(TaskError):
        tasks.update_task(db, tid, {"status": bad}, actor=ADMIN, now=now)
    assert _snapshot(db) == before


def test_reopen_completed_task(db, now) -> None:
    tid = _task(db, now)
    tasks.update_task(db, tid, {"status": "COMPLETED"}, actor=ADMIN, now=now)
    assert tasks.get_task(db, tid).completed_at
    task = tasks.update_task(db, tid, {"status": "PENDING"}, actor=ADMIN, now=now)
    assert task.status == "PENDING" and task.completed_at is None


def test_only_assignee_or_admin_can_modify(db, now) -> None:
    assigned = _task(db, now, assignees=[("u-alice", "가나다")])
    unassigned = _task(db, now, title="담당자 없음")

    tasks.update_task(db, assigned, {"status": "COMPLETED"}, actor=ALICE, now=now)
    with pytest.raises(PermissionDenied):
        tasks.update_task(db, assigned, {"title": "남의 업무"}, actor=BOB, now=now)
    with pytest.raises(PermissionDenied):
        tasks.update_task(db, unassigned, {"status": "COMPLETED"}, actor=ALICE, now=now)
    tasks.update_task(db, unassigned, {"status": "COMPLETED"}, actor=ADMIN, now=now)


def test_ai_cannot_update_directly(db, now) -> None:
    tid = _task(db, now)
    with pytest.raises(PermissionDenied):
        tasks.update_task(db, tid, {"status": "COMPLETED"}, actor=Actor.ai(), now=now)


def test_manual_edits_are_recorded_as_manual_fields(db, now) -> None:
    tid = tasks.create_task(db, title="AI가 만든 업무", actor=Actor.ai(), now=now)
    assert tasks.get_task(db, tid).manual_fields == []
    tasks.update_task(db, tid, {"due_date": "2026-12-09"}, actor=ADMIN, now=now)
    assert tasks.get_task(db, tid).manual_fields == ["due_date"]


def test_dedupe_key_prevents_duplicates(db, now) -> None:
    first = tasks.create_task(db, title="a", actor=Actor.ai(), now=now, dedupe_key="k1")
    second = tasks.create_task(db, title="a", actor=Actor.ai(), now=now, dedupe_key="k1")
    assert first is not None and second is None
    assert len(tasks.list_tasks(db)) == 1


def test_invalid_values_are_rejected(db, now) -> None:
    with pytest.raises(TaskError):
        tasks.create_task(db, title="x", due_date="2026-13-40", actor=ALICE, now=now)
    with pytest.raises(TaskError):
        tasks.create_task(db, title="   ", actor=ALICE, now=now)
    with pytest.raises(TaskError):
        tasks.create_event(
            db, title="x", start_date="2026-12-01", start_time="25:00", actor=ALICE, now=now
        )
    assert tasks.list_tasks(db) == []


def test_items_only_from_excluded_channel_are_hidden(db, now) -> None:
    _add_message(db, "m1", "pub")
    _add_message(db, "m2", "secret")
    _add_message(db, "m3", "secret")
    from_pub = _task(db, now, title="공개", source_message_ids=["m1"])
    mixed = _task(db, now, title="섞임", source_message_ids=["m1", "m2"])
    only_secret = _task(db, now, title="비밀", source_message_ids=["m3"])
    manual = _task(db, now, title="수동")
    event = tasks.create_event(
        db,
        title="비밀 행사",
        start_date="2026-12-03",
        source_message_ids=["m3"],
        actor=ALICE,
        now=now,
    )
    assert len(tasks.list_tasks(db)) == 4

    collector.exclude_now(db, "secret", "COMMAND", now)

    visible = {t.id for t in tasks.list_tasks(db)}
    assert visible == {from_pub, mixed, manual}
    assert tasks.get_task(db, only_secret) is None
    assert tasks.get_task(db, only_secret, include_hidden=True) is not None
    assert tasks.list_events(db, "2026-12-01", "2026-12-31") == []
    assert tasks.get_event(db, event) is None


def test_list_filters(db, now) -> None:
    a = _task(db, now, title="a", assignees=[("u-alice", "가나다")], due_date="2026-12-02")
    _task(db, now, title="b", assignees=[("u-bob", "라마바")])
    done = _task(db, now, title="c", assignees=[("u-alice", "가나다")])
    tasks.update_task(db, done, {"status": "COMPLETED"}, actor=ADMIN, now=now)
    assert [t.id for t in tasks.list_tasks(db, assignee_id="u-alice")] == [a]
    assert [t.title for t in tasks.tasks_completed_between(db, "2026-12-01", "2026-12-02")] == ["c"]


# --- 제안 ---------------------------------------------------------------------------


def _update_proposal(db, now, tid, changes, key="p1", sources=()) -> int:
    pid = tasks.create_proposal(
        db,
        item_type="task",
        kind="update",
        target_id=tid,
        proposed=changes,
        source_message_ids=list(sources),
        dedupe_key=key,
        now=now,
    )
    assert pid is not None
    return pid


def test_update_proposal_stores_target_version_and_applies_on_approval(db, now) -> None:
    tid = _task(db, now)
    pid = _update_proposal(db, now, tid, {"status": "COMPLETED"})
    p = tasks.get_proposal(db, pid)
    assert (p.target_id, p.target_version, p.status) == (tid, 1, "PENDING")
    assert tasks.get_task(db, tid).status == "PENDING"  # 제안만으로는 바뀌지 않는다

    decision, _ = tasks.decide_proposal(db, pid, approve=True, actor=ADMIN, now=now)

    assert decision == Decision.APPLIED
    assert tasks.get_task(db, tid).status == "COMPLETED"
    log = [r for r in tasks.history(db, "task", tid) if r["action"] == "update"]
    assert log[0]["actor_id"] == "u-admin" and log[0]["proposal_id"] == pid


def test_approving_twice_applies_once(db, now) -> None:
    tid = _task(db, now)
    pid = _update_proposal(db, now, tid, {"title": "새 제목"})
    first, _ = tasks.decide_proposal(db, pid, approve=True, actor=ADMIN, now=now)
    second, _ = tasks.decide_proposal(db, pid, approve=True, actor=ADMIN, now=now)
    assert (first, second) == (Decision.APPLIED, Decision.ALREADY_DECIDED)
    assert tasks.get_task(db, tid).version == 2
    assert len([r for r in tasks.history(db, "task", tid) if r["action"] == "update"]) == 1


def test_stale_proposal_is_not_applied(db, now) -> None:
    tid = _task(db, now, assignees=[("u-alice", "가나다")])
    pid = _update_proposal(db, now, tid, {"due_date": "2026-12-20"})
    tasks.update_task(db, tid, {"due_date": "2026-12-15"}, actor=ALICE, now=now)

    decision, message = tasks.decide_proposal(db, pid, approve=True, actor=ADMIN, now=now)

    assert decision == Decision.STALE
    assert "바뀌" in message
    assert tasks.get_task(db, tid).due_date == "2026-12-15"
    assert tasks.get_proposal(db, pid).status == "STALE"


def test_reject_and_permissions(db, now) -> None:
    tid = _task(db, now)
    pid = _update_proposal(db, now, tid, {"status": "CANCELLED"})
    with pytest.raises(PermissionDenied):
        tasks.decide_proposal(db, pid, approve=True, actor=ALICE, now=now)
    decision, _ = tasks.decide_proposal(db, pid, approve=False, actor=ADMIN, now=now)
    assert decision == Decision.REJECTED
    assert tasks.get_task(db, tid).status == "PENDING"


def test_invalid_transition_at_approval_is_rejected_without_change(db, now) -> None:
    tid = _task(db, now)
    tasks.update_task(db, tid, {"status": "CANCELLED"}, actor=ADMIN, now=now)
    pid = _update_proposal(db, now, tid, {"status": "COMPLETED"})
    decision, _ = tasks.decide_proposal(db, pid, approve=True, actor=ADMIN, now=now)
    assert decision == Decision.INVALID
    assert tasks.get_task(db, tid).status == "CANCELLED"
    assert tasks.get_proposal(db, pid).status == "REJECTED"


def test_create_proposal_approval_creates_item_with_sources(db, now) -> None:
    _add_message(db, "m1", "pub")
    pid = tasks.create_proposal(
        db,
        item_type="event",
        kind="create",
        proposed={"title": "총회", "start_date": "2026-12-10", "start_time": "18:00"},
        source_message_ids=["m1"],
        dedupe_key="c1",
        now=now,
    )
    assert tasks.list_events(db, "2026-12-01", "2026-12-31") == []
    decision, _ = tasks.decide_proposal(db, pid, approve=True, actor=ADMIN, now=now)
    assert decision == Decision.APPLIED
    [event] = tasks.list_events(db, "2026-12-01", "2026-12-31")
    assert (event.title, event.start_time, event.source_message_ids) == ("총회", "18:00", ["m1"])


def test_duplicate_proposals_are_ignored_and_hidden_ones_not_counted(db, now) -> None:
    _add_message(db, "m1", "secret")
    tid = _task(db, now)
    assert _update_proposal(db, now, tid, {"title": "x"}, key="same", sources=["m1"])
    assert (
        tasks.create_proposal(
            db,
            item_type="task",
            kind="update",
            target_id=tid,
            proposed={"title": "x"},
            source_message_ids=["m1"],
            dedupe_key="same",
            now=now,
        )
        is None
    )
    assert tasks.pending_proposal_count(db) == 1
    collector.exclude_now(db, "secret", "COMMAND", now)
    assert tasks.pending_proposal_count(db) == 0
    assert tasks.pending_proposals(db) == []


def test_event_changes_are_admin_only(db, now) -> None:
    eid = tasks.create_event(db, title="행사", start_date="2026-12-10", actor=ALICE, now=now)
    with pytest.raises(PermissionDenied):
        tasks.update_event(db, eid, {"status": "CANCELLED"}, actor=ALICE, now=now)
    event = tasks.update_event(db, eid, {"status": "CANCELLED"}, actor=ADMIN, now=now)
    assert event.status == "CANCELLED" and event.version == 2
