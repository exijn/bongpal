"""T8 명령어, 검토, 채널 관리 테스트."""

from __future__ import annotations

from pathlib import Path

import pytest

from bongpal import collector, commands, render, tasks
from bongpal.db.migrate import connect, run_migrations
from bongpal.tasks import Actor, PermissionDenied, TaskError
from tests.fakes import BOT_ID, GUILD_ID, FakeRest, ch, days_ago, msg_id, raw_message, resolution

MEMBER_ROLE = "r-member"
ADMIN_ROLE = "r-admin"


def _res(channels=None):
    return resolution(channels or [ch("out", "briefing"), ch("pub", "잡담")], member_role="운영진")


def test_actor_for_checks_guild_member_and_admin_roles() -> None:
    res = _res()
    assert commands.actor_for("u1", {MEMBER_ROLE}, res, "other-guild") is None
    assert commands.actor_for("u1", set(), res, GUILD_ID) is None
    member = commands.actor_for("u1", {MEMBER_ROLE}, res, GUILD_ID)
    assert member.is_member and not member.is_admin
    admin = commands.actor_for("u2", {ADMIN_ROLE}, res, GUILD_ID)
    assert admin.is_admin
    assert commands.actor_for("u1", set(), None, GUILD_ID) is None

    everyone = resolution([ch("out", "briefing")], member_role="everyone")
    assert commands.actor_for("u3", set(), everyone, GUILD_ID).is_member


ALL_COMMANDS = ["todo", "mytodo", "today", "task", "sync", "review", "status", "channel"]


@pytest.mark.parametrize("name", ALL_COMMANDS)
def test_non_members_cannot_use_any_command(name) -> None:
    with pytest.raises(PermissionDenied):
        commands.check_access(None, name)


@pytest.mark.parametrize("name", ["review", "status", "channel"])
def test_admin_only_commands(name) -> None:
    with pytest.raises(PermissionDenied):
        commands.check_access(Actor("user", "u", is_member=True), name)
    commands.check_access(Actor("user", "u", is_admin=True, is_member=True), name)


MEMBER = Actor("user", "u-alice", is_member=True)
OTHER = Actor("user", "u-bob", is_member=True)
ADMIN = Actor("user", "u-admin", is_admin=True, is_member=True)


def test_unauthorized_changes_are_all_rejected(db, now) -> None:
    commands.task_create(db, MEMBER, now, title="포스터", assignee=("u-alice", "가나다"))
    [task] = tasks.list_tasks(db)
    before = db.execute("SELECT * FROM change_log").fetchall()

    with pytest.raises(PermissionDenied):
        commands.task_edit(db, OTHER, now, task.id, title="뺏기")
    with pytest.raises(PermissionDenied):
        commands.task_done(db, OTHER, now, task.id)
    pid = tasks.create_proposal(
        db,
        item_type="task",
        kind="update",
        target_id=task.id,
        proposed={"status": "COMPLETED"},
        source_message_ids=[],
        dedupe_key="k",
        now=now,
    )
    with pytest.raises(PermissionDenied):
        commands.review_decide(db, MEMBER, now, "approve", pid)
    with pytest.raises(PermissionDenied):
        commands.channel_exclude(db, MEMBER, now, _res(), "잡담")
    with pytest.raises(PermissionDenied):
        commands.channel_include(db, MEMBER, "잡담")

    assert db.execute("SELECT * FROM change_log").fetchall() == before
    assert tasks.get_proposal(db, pid).status == "PENDING"
    assert collector.list_exclusions(db) == []


def test_assignee_can_edit_and_complete(db, now) -> None:
    commands.task_create(db, MEMBER, now, title="포스터", assignee=("u-alice", "가나다"))
    [task] = tasks.list_tasks(db)
    reply = commands.task_edit(
        db, MEMBER, now, task.id, due_date="2026-12-09", status="IN_PROGRESS"
    )
    assert "고쳤어요" in reply.text
    commands.task_done(db, MEMBER, now, task.id)
    assert tasks.get_task(db, task.id).status == "COMPLETED"
    with pytest.raises(TaskError):
        commands.task_edit(db, MEMBER, now, task.id, due_date="내일")


def test_review_button_pressed_twice_applies_once(db, now) -> None:
    tid = tasks.create_task(db, title="포스터", actor=Actor.ai(), now=now)
    pid = tasks.create_proposal(
        db,
        item_type="task",
        kind="update",
        target_id=tid,
        proposed={"status": "COMPLETED"},
        source_message_ids=[],
        dedupe_key="k",
        now=now,
    )
    custom_id = commands.review_button_id("approve", pid)
    action, parsed_pid = commands.parse_review_button(custom_id)

    first = commands.review_decide(db, ADMIN, now, action, parsed_pid)
    second = commands.review_decide(db, ADMIN, now, action, parsed_pid)

    assert "반영" in first.text and "이미 처리" in second.text
    assert tasks.get_task(db, tid).version == 2


def test_approval_after_concurrent_change_informs_and_does_not_overwrite(db, now) -> None:
    tid = tasks.create_task(db, title="포스터", actor=Actor.ai(), now=now)
    pid = tasks.create_proposal(
        db,
        item_type="task",
        kind="update",
        target_id=tid,
        proposed={"title": "AI가 바꾼 제목"},
        source_message_ids=[],
        dedupe_key="k",
        now=now,
    )
    commands.task_edit(db, ADMIN, now, tid, title="사람이 바꾼 제목")
    reply = commands.review_decide(db, ADMIN, now, "approve", pid)
    assert "바뀌어서 적용하지 않았어요" in reply.text
    assert tasks.get_task(db, tid).title == "사람이 바꾼 제목"


def test_review_list_survives_restart(tmp_path: Path, now) -> None:
    path = str(tmp_path / "bongpal.db")
    conn = connect(path)
    run_migrations(conn)
    tid = tasks.create_task(conn, title="포스터", actor=Actor.ai(), now=now)
    tasks.create_proposal(
        conn,
        item_type="task",
        kind="update",
        target_id=tid,
        proposed={"status": "COMPLETED"},
        source_message_ids=[],
        dedupe_key="k",
        now=now,
    )
    conn.close()

    reopened = connect(path)  # 재시작
    try:
        reply = commands.review_list(reopened, GUILD_ID)
        assert "검토 대기 1건" in reply.text and "상태 → 완료" in reply.text
        assert reply.review_items and reply.review_items[0][0] == 1
    finally:
        reopened.close()


def test_review_list_pages_and_parse_rejects_foreign_ids(db, now) -> None:
    for i in range(7):
        tasks.create_proposal(
            db,
            item_type="task",
            kind="create",
            proposed={"title": f"제안{i}", "assignees": []},
            source_message_ids=[],
            dedupe_key=f"k{i}",
            now=now,
        )
    reply = commands.review_list(db, GUILD_ID)
    assert len(reply.review_items) == commands.REVIEW_PAGE_SIZE
    assert "검토 대기 7건" in reply.text
    assert commands.parse_review_button("other:approve:1") is None
    assert commands.parse_review_button("bongpal:review:delete:1") is None
    assert commands.parse_review_button("bongpal:review:approve:x") is None


async def test_channel_exclude_stops_collection_and_purges_immediately(db, now) -> None:
    rest = FakeRest()
    at = days_ago(now, 1)
    rest.add("pub", raw_message(msg_id(at), "pub", "곧 지워질 본문", at))
    res = _res()
    await collector.collect(
        db,
        rest,
        res,
        bot_user_id=BOT_ID,
        now=now,
        backfill_days=14,
        rescan_days=7,
        retention_days=30,
    )
    tid = tasks.create_task(
        db, title="잡담에서 나온 업무", source_message_ids=[msg_id(at)], actor=Actor.ai(), now=now
    )

    reply, changed = commands.channel_exclude(db, ADMIN, now, res, "잡담")

    assert changed and "제외했어요" in reply.text
    assert db.execute("SELECT content FROM messages").fetchone()[0] is None
    assert collector.pending_messages(db) == []
    assert tasks.get_task(db, tid) is None
    assert [r["reason"] for r in collector.list_exclusions(db)] == ["COMMAND"]
    # 다음 해석부터는 DB 제외 목록이 반영된다.
    after = resolution(
        [ch("out", "briefing"), ch("pub", "잡담")], collector.excluded_ids(db), "운영진"
    )
    assert dict(after.skipped)["pub"] == "EXCLUDED"

    listing = commands.channel_list(db, ADMIN, after)
    assert "잡담" in listing.text and "명령어" in listing.text
    reply, changed = commands.channel_include(db, ADMIN, "잡담")
    assert changed and collector.list_exclusions(db) == []


def test_channel_exclude_ambiguous_or_missing_name(db, now) -> None:
    res = _res([ch("out", "briefing"), ch("a", "회의-1"), ch("b", "회의-2")])
    reply, changed = commands.channel_exclude(db, ADMIN, now, res, "회의")
    assert not changed and "여러 채널" in reply.text
    reply, changed = commands.channel_exclude(db, ADMIN, now, res, "없는")
    assert not changed and collector.list_exclusions(db) == []


def test_category_exclusion_purges_children(db, now) -> None:
    res = _res(
        [ch("out", "briefing"), ch("cat", "동아리방", 4), ch("c1", "가-방", parent_id="cat")]
    )
    db.execute(
        "INSERT INTO sources (id, top_channel_id, kind, name, state, updated_at)"
        " VALUES ('c1', 'c1', 'text', '가-방', 'ACTIVE', 'x')"
    )
    db.commit()
    commands.channel_exclude(db, ADMIN, now, res, "동아리방")
    assert db.execute("SELECT state FROM sources WHERE id = 'c1'").fetchone()[0] == "EXCLUDED"


def test_views_render_and_escape_mentions(db, now) -> None:
    commands.task_create(
        db,
        MEMBER,
        now,
        title="@everyone <@123> 포스터",
        due_date="2026-11-30",
        assignee=("u-alice", "가나다"),
    )
    todo = commands.todo(db, GUILD_ID, now, "Asia/Seoul").text
    assert "@everyone" not in todo and "<@123>" not in todo
    assert "(지남)" in todo
    assert "내 업무** (1건)" in commands.mytodo(db, GUILD_ID, MEMBER, now, "Asia/Seoul").text
    assert "기한 지남" in commands.today_view(db, GUILD_ID, now, "Asia/Seoul").text
    status = commands.status_view(db, _res(), now, "Asia/Seoul").text
    assert "아직 실행 기록이 없어요" in status
    assert render.safe("<#55> @here") == "<#\u200b55> @\u200bhere"


def test_fit_lines_and_split_messages_respect_limit() -> None:
    lines = [f"줄 {i} " + "가" * 50 for i in range(200)]
    text = render.fit_lines(lines, limit=500)
    assert len(text) <= 500 and "외" in text
    chunks = render.split_messages("\n".join(lines), limit=500)
    assert all(len(c) <= 500 for c in chunks)
    assert "\n".join(chunks) == "\n".join(lines)
