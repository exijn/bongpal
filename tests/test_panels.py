"""버튼, 선택 메뉴, 입력 창, 검토, 상태, 미리보기 테스트."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from bongpal import briefing, panels, tasks, ui
from bongpal.db.migrate import connect, run_migrations
from bongpal.panels import Ctx
from bongpal.tasks import Actor, PermissionDenied, TaskError
from tests.fakes import GUILD_ID, assert_limits, ch, flat, resolution

ALICE = Actor("user", "u-alice", is_member=True)
BOB = Actor("user", "u-bob", is_member=True)
ADMIN = Actor("user", "u-admin", is_admin=True, is_member=True)
MINE = [("u-alice", "가나다")]


def ctx(db, now, actor=ALICE) -> Ctx:
    return Ctx(db, GUILD_ID, actor, now, "Asia/Seoul")


def press(c: Ctx, button, values=(), **fields) -> ui.Reply:
    """화면에 있는 버튼이나 메뉴를 누른다."""
    custom_id = button if isinstance(button, str) else button.custom_id
    reply = panels.handle(c, custom_id, list(values), fields)
    assert reply is not None, custom_id
    assert_limits(reply)
    return reply


def find(reply: ui.Reply, label: str) -> ui.Button:
    return next(b for r in reply.rows if isinstance(r, list) for b in r if b.label == label)


def labels(reply: ui.Reply) -> list[str]:
    return [b.label for r in reply.rows if isinstance(r, list) for b in r]


def menu(reply: ui.Reply) -> ui.Select:
    return next(r for r in reply.rows if isinstance(r, ui.Select))


def brief_button(label: str) -> ui.Button:
    return next(b for b in briefing.buttons()[0] if b.label == label)


def make(db, now, title="포스터", assignees=MINE, **kw) -> int:
    return tasks.create_task(db, title=title, assignees=assignees, actor=Actor.ai(), now=now, **kw)


# --- 목록 ---------------------------------------------------------------------------


def test_my_and_all_lists_from_briefing(db, now) -> None:
    make(db, now, "내 일")
    make(db, now, "남의 일", [("u-bob", "라마바")])
    mine = press(ctx(db, now), brief_button("내 업무"))
    assert "내 일" in flat(mine) and "남의 일" not in flat(mine)
    everything = press(ctx(db, now), brief_button("전체 업무"))
    assert "내 일" in flat(everything) and "남의 일" in flat(everything)
    assert not mine.edit and not everything.edit  # 모두가 보는 브리핑을 바꾸지 않는다


def test_lists_page_with_previous_and_next(db, now) -> None:
    for i in range(23):
        make(db, now, f"업무{i:02d}")
    c = ctx(db, now)
    first = press(c, brief_button("전체 업무"))
    assert find(first, "이전").disabled and not find(first, "다음").disabled
    assert first.embeds[0].footer.text == "1/3쪽" and len(menu(first).options) == 10
    last = press(c, find(press(c, find(first, "다음")), "다음"))
    assert last.edit and "업무22" in flat(last) and "업무09" not in flat(last)
    assert find(last, "다음").disabled
    assert "업무10" in flat(press(c, find(last, "이전")))

    for t in tasks.list_tasks(db)[5:]:  # 그사이 업무가 줄면 있는 쪽을 보여 준다
        tasks.update_task(db, t.id, {"status": "CANCELLED"}, actor=ADMIN, now=now)
    shrunk = press(c, find(first, "다음"))
    assert "업무00" in flat(shrunk) and "이전" not in labels(shrunk)


def test_empty_lists(db, now) -> None:
    c = ctx(db, now)
    for label in ("내 업무", "전체 업무", "완료 처리"):
        reply = press(c, brief_button(label))
        assert "없어요" in flat(reply) and reply.rows == []
    assert "없어요" in flat(panels.today_view(c))


def test_today_view_has_overdue_today_and_events(db, now) -> None:
    make(db, now, "지난 일", due_date="2026-11-30")
    make(db, now, "오늘 일", due_date="2026-12-01")
    make(db, now, "내일 일", due_date="2026-12-02")
    tasks.create_event(db, title="행사", start_date="2026-12-01", actor=Actor.ai(), now=now)
    reply = panels.today_view(ctx(db, now))
    assert [e.title for e in reply.embeds] == ["오늘까지 할 일 2건", "오늘 일정"]
    assert "내일 일" not in flat(reply)
    detail = press(ctx(db, now), menu(reply), [menu(reply).options[0].value])
    assert "오늘 일정" in flat(press(ctx(db, now), find(detail, "목록으로")))


def test_long_text_everywhere_fits_discord_limits(db, now) -> None:
    bad = "[*_`~|\\()]@everyone😀" * 10
    for _ in range(30):
        make(db, now, bad, [(f"u{j}", bad) for j in range(20)], description=bad * 5)
    c = ctx(db, now, ADMIN)
    everything = press(c, brief_button("전체 업무"))
    press(c, menu(everything), [menu(everything).options[0].value])
    press(c, brief_button("완료 처리"))
    tasks.update_task(db, 1, {"due_date": "2026-12-01"}, actor=ADMIN, now=now)
    assert_limits(panels.today_view(c))


# --- 완료와 되돌리기 --------------------------------------------------------------------


def test_done_menu_only_offers_tasks_the_user_may_complete(db, now) -> None:
    make(db, now, "내 일")
    make(db, now, "남의 일", [("u-bob", "라마바")])
    make(db, now, "주인 없는 일", [])
    member = menu(press(ctx(db, now), brief_button("완료 처리")))
    assert [o.label for o in member.options] == ["내 일"]
    admin = menu(press(ctx(db, now, ADMIN), brief_button("완료 처리")))
    assert len(admin.options) == 3


def test_done_menu_pages_past_25_options(db, now) -> None:
    for i in range(30):
        make(db, now, f"업무{i:02d}")
    c = ctx(db, now)
    first = press(c, brief_button("완료 처리"))
    assert len(menu(first).options) == ui.MAX_OPTIONS
    second = press(c, find(first, "다음"))
    assert [o.label for o in menu(second).options] == [f"업무{i}" for i in range(25, 30)]


def test_complete_then_undo_keeps_history(db, now) -> None:
    tid = make(db, now)
    tasks.update_task(db, tid, {"status": "BLOCKED"}, actor=ALICE, now=now)
    c = ctx(db, now)
    done = press(c, menu(press(c, brief_button("완료 처리"))), [str(tid)])
    assert "완료했어요" in flat(done)
    assert tasks.get_task(db, tid).status == "COMPLETED"

    button = find(done, "되돌리기")
    assert "되돌렸어요" in flat(press(c, button))
    task = tasks.get_task(db, tid)
    assert task.status == "BLOCKED" and task.completed_at is None
    assert "되돌렸어요" in flat(press(c, button))  # 두 번 눌러도 한 번만
    assert tasks.get_task(db, tid).version == task.version
    changes = [(r["old_value"], r["new_value"]) for r in tasks.history(db, "task", tid)][1:]
    assert changes == [
        ("PENDING", "BLOCKED"),
        ("BLOCKED", "COMPLETED"),
        ("COMPLETED", "BLOCKED"),
    ]


def test_double_click_completes_once_and_keeps_undo(db, now) -> None:
    tid = make(db, now)
    c = ctx(db, now)
    select = menu(press(c, brief_button("완료 처리")))
    press(c, select, [str(tid)])
    again = press(c, select, [str(tid)])
    assert "되돌리기" in labels(again)
    assert tasks.get_task(db, tid).version == 2
    other = press(ctx(db, now, ADMIN), select, [str(tid)])
    assert "이미 완료" in flat(other) and "되돌리기" not in labels(other)


def test_undo_refused_after_task_changed(db, now) -> None:
    tid = make(db, now)
    c = ctx(db, now)
    button = find(press(c, menu(press(c, brief_button("완료 처리"))), [str(tid)]), "되돌리기")
    tasks.update_task(db, tid, {"title": "새 제목"}, actor=ADMIN, now=now)
    assert "되돌릴 수 없어요" in flat(press(c, button))
    assert tasks.get_task(db, tid).status == "COMPLETED"


def test_permissions_are_checked_on_every_press(db, now) -> None:
    tid = make(db, now)
    alice, bob = ctx(db, now), ctx(db, now, BOB)
    detail = press(alice, menu(press(alice, brief_button("내 업무"))), [str(tid)])
    before = len(tasks.history(db, "task", tid))
    for label in ("진행 중", "완료", "막힘", "수정"):
        with pytest.raises(PermissionDenied):
            press(bob, find(detail, label))
    save = find(detail, "수정").custom_id.replace(":edit:", ":save:")
    with pytest.raises(PermissionDenied):
        press(bob, save, title="뺏기", due="")
    with pytest.raises(PermissionDenied):
        press(bob, "bongpal:finish:0", [str(tid)])

    done = press(alice, find(detail, "완료"))
    with pytest.raises(PermissionDenied):
        press(bob, find(done, "되돌리기"))
    # 담당자에서 빠지면 예전 화면의 버튼도 더는 듣지 않는다.
    tasks.update_task(db, tid, {"assignees": []}, actor=ADMIN, now=now)
    with pytest.raises(PermissionDenied):
        press(alice, find(done, "되돌리기"))
    assert len(tasks.history(db, "task", tid)) == before + 2


# --- 상세와 입력 창 ----------------------------------------------------------------------


def test_detail_shows_fields_and_buttons_by_permission(db, now) -> None:
    tid = make(db, now, due_date="2026-12-03")
    mine = panels.task_detail(ctx(db, now), tid)
    for text in ("포스터", "대기", "2026-12-03(목) · D-2", "가나다"):
        assert text in flat(mine)
    assert labels(mine) == ["진행 중", "완료", "막힘", "수정", "목록으로"]
    assert labels(panels.task_detail(ctx(db, now, BOB), tid)) == ["목록으로"]


def test_detail_status_buttons_and_stale_screen(db, now) -> None:
    tid = make(db, now)
    c = ctx(db, now)
    detail = panels.task_detail(c, tid)
    started = press(c, find(detail, "진행 중"))
    assert tasks.get_task(db, tid).status == "IN_PROGRESS"
    assert find(started, "진행 중").disabled
    press(c, find(detail, "진행 중"))  # 두 번 누르기
    assert tasks.get_task(db, tid).version == 2
    stale = press(c, find(detail, "막힘"))  # 예전 화면의 다른 버튼
    assert "바뀌어서" in flat(stale) and tasks.get_task(db, tid).status == "IN_PROGRESS"
    assert "바뀌어서" in flat(press(c, find(detail, "수정")))

    press(c, find(started, "완료"))
    press(c, find(started, "막힘"))  # 완료한 업무를 예전 버튼이 다시 열지 못한다
    assert tasks.get_task(db, tid).status == "COMPLETED"


def test_edit_modal_changes_title_and_due(db, now) -> None:
    tid = make(db, now, due_date="2026-12-03")
    c = ctx(db, now)
    modal = press(c, find(panels.task_detail(c, tid), "수정")).modal
    assert [i.value for i in modal.inputs] == ["포스터", "2026-12-03"]
    bad = press(c, modal.custom_id, title="새 제목", due="언젠가")
    assert "고치지 않았어요" in flat(bad) and tasks.get_task(db, tid).title == "포스터"
    press(c, modal.custom_id, title="새 제목", due="내일")
    task = tasks.get_task(db, tid)
    assert (task.title, task.due_date) == ("새 제목", "2026-12-02")
    assert "고치지 않았어요" in flat(press(c, modal.custom_id, title="또", due=""))  # 예전 창
    modal = press(c, find(panels.task_detail(c, tid), "수정")).modal
    press(c, modal.custom_id, title="새 제목", due="")
    assert tasks.get_task(db, tid).due_date is None


def test_any_member_can_add_a_task(db, now) -> None:
    c = ctx(db, now, BOB)
    modal = press(c, brief_button("업무 추가")).modal
    assert [i.required for i in modal.inputs] == [True, False]
    reply = press(c, modal.custom_id, title="현수막 주문", due="1/15")
    [task] = tasks.list_tasks(db)
    assert (task.title, task.due_date, task.origin) == ("현수막 주문", "2027-01-15", "MANUAL")
    assert "추가했어요" in flat(reply) and "2027-01-15(금)" in flat(reply) and not reply.edit

    bad = press(c, modal.custom_id, title="또", due="13/40")
    assert "등록하지 않았어요" in flat(bad) and press(c, find(bad, "다시 입력")).modal
    assert "비어" in flat(press(c, modal.custom_id, title="  ", due=""))
    assert len(tasks.list_tasks(db)) == 1


def test_parse_due() -> None:
    today = date(2026, 12, 20)
    good = {
        "1/15": "2027-01-15",
        "12/20": "2026-12-20",
        " 내일 ": "2026-12-21",
        "오늘": "2026-12-20",
        "2027-01-15": "2027-01-15",
        "2026-12-01": "2026-12-01",
        "": None,
    }
    assert {k: panels.parse_due(k, today) for k in good} == good
    for bad in ("2/30", "2027-02-30", "다음 주", "1-15", "0/0", "20270115", "１/15"):
        with pytest.raises(TaskError):
            panels.parse_due(bad, today)


# --- 재시작과 알 수 없는 버튼 --------------------------------------------------------------


def test_buttons_work_after_restart_with_current_data(tmp_path, now) -> None:
    path = str(tmp_path / "b.db")
    conn = connect(path)
    run_migrations(conn)
    tid = make(conn, now)
    old_list = press(ctx(conn, now), brief_button("내 업무"))
    old_detail = panels.task_detail(ctx(conn, now), tid)
    conn.close()

    conn = connect(path)  # 재시작
    try:
        c = ctx(conn, now + timedelta(days=3))
        tasks.update_task(conn, tid, {"title": "바뀐 제목"}, actor=ADMIN, now=now)
        assert "바뀐 제목" in flat(press(c, menu(old_list), [str(tid)]))
        assert "바뀌어서" in flat(press(c, find(old_detail, "완료")))
        assert "바뀐 제목" in flat(press(c, brief_button("전체 업무")))
    finally:
        conn.close()


def test_unknown_or_broken_ids_are_ignored(db, now) -> None:
    c = ctx(db, now, ADMIN)
    for custom_id in (
        "other:brief:my",
        "bongpal:nothing",
        "bongpal:list:secret:0",
        "bongpal:list:my:x",
        "bongpal:set:1:1:CANCELLED:my:0",
        "bongpal:open:my:0",
        "bongpal:review:delete:1",
        "bongpal:review:approve:x",
    ):
        assert panels.handle(c, custom_id, [], {}) is None
    assert "찾을 수 없어요" in flat(press(c, "bongpal:open:my:0", ["999"]))


# --- 검토 ---------------------------------------------------------------------------


def propose(db, now, key="k", target=None, **proposed) -> int:
    return tasks.create_proposal(
        db,
        item_type="task",
        kind="update" if target else "create",
        target_id=target,
        proposed=proposed,
        source_message_ids=[],
        dedupe_key=key,
        reason="요청을 받아들였다",
        now=now,
    )


def test_review_shows_one_proposal_with_before_and_after(db, now) -> None:
    tid = make(db, now)
    propose(db, now, "a", tid, status="COMPLETED", due_date="2026-12-04")
    propose(db, now, "b", title="새 업무", assignees=[["u-bob", "라마바"]])
    c = ctx(db, now, ADMIN)
    first = panels.review(c)
    text = flat(first)
    assert "**상태** 대기 → **완료**" in text and "**마감** 없음 → **2026-12-04(금)**" in text
    assert "요청을 받아들였다" in text and "남은 제안 2건" in text and "새 업무" not in text
    assert labels(first) == ["승인", "반려", "다음"]
    second = press(c, find(first, "다음"))
    assert "새 업무" in flat(second) and "라마바" in flat(second)
    assert "포스터" in flat(press(c, find(second, "다음")))  # 끝이면 처음으로


def test_review_double_click_applies_once_and_never_hits_next(db, now) -> None:
    tid = make(db, now)
    propose(db, now, "a", tid, status="COMPLETED")
    propose(db, now, "b", title="새 업무", assignees=[])
    c = ctx(db, now, ADMIN)
    approve = find(panels.review(c), "승인")
    result = press(c, approve)
    assert "승인해서 반영" in flat(result) and labels(result) == ["다음"]
    assert "이미 처리된 제안이에요 (승인)" in flat(press(c, approve))
    assert tasks.get_task(db, tid).version == 2 and tasks.pending_proposal_count(db) == 1
    last = press(c, find(press(c, find(result, "다음")), "반려"))
    assert "반려했어요" in flat(last) and last.rows == []
    assert "검토할 제안이 없어요" in flat(panels.review(c))


def test_review_is_admin_only_and_does_not_overwrite_changed_task(db, now) -> None:
    tid = make(db, now)
    propose(db, now, "a", tid, title="AI 제목")
    approve = find(panels.review(ctx(db, now, ADMIN)), "승인")
    for custom_id in (approve.custom_id, "bongpal:review:next:0"):
        with pytest.raises(PermissionDenied):
            panels.handle(ctx(db, now), custom_id, [], {})
    tasks.update_task(db, tid, {"title": "사람 제목"}, actor=ADMIN, now=now)
    assert "바뀌어서 적용하지 않았어요" in flat(press(ctx(db, now, ADMIN), approve))
    assert tasks.get_task(db, tid).title == "사람 제목"


# --- 상태와 미리보기 ---------------------------------------------------------------------


def test_status_shows_runs_errors_and_excluded_channels(db, now) -> None:
    c = ctx(db, now, ADMIN)
    res = resolution([ch("out", "briefing"), ch("pub", "잡담")])
    assert "아직 실행 기록이 없어요" in flat(panels.status(c, res))
    for stage, state, error, excluded in (
        ("collect", "OK", None, '[["pub", "VISIBILITY"]]'),
        ("analyze", "FAILED", "AI_AUTH", "[]"),
        ("post", "OK", None, "[]"),
    ):
        db.execute(
            "INSERT INTO run_log (run_key, stage, status, started_at, error, excluded_channels)"
            " VALUES ('2026-12-01:morning', ?, ?, '2026-11-30T22:30:00+00:00', ?, ?)",
            (stage, state, error, excluded),
        )
    db.commit()
    reply = panels.status(c, res)
    assert_limits(reply)
    text = flat(reply)
    assert "`12/1 07:30` 아침 · 수집 ✅ 분석 ❌ 게시 ✅" in text
    assert "AI\\_AUTH" in text and "잡담(공개 범위)" in text
    with pytest.raises(PermissionDenied):
        panels.status(ctx(db, now), res)


def test_preview_changes_nothing_and_is_admin_only(db, now) -> None:
    make(db, now, due_date="2026-12-01")
    db.execute(
        "INSERT INTO sources (id, top_channel_id, kind, name, state, announce_pending, updated_at)"
        " VALUES ('n', 'n', 'text', '새채널', 'ACTIVE', 1, 'x')"
    )
    db.commit()
    before = list(db.iterdump())
    for kind in briefing.KINDS:
        reply = panels.preview(ctx(db, now, ADMIN), kind)
        assert_limits(reply)
        assert "포스터" in flat(reply) and "새채널" in flat(reply)
        assert briefing.PREVIEW_FOOTER in flat(reply)
        assert briefing.MARKER_PREFIX not in flat(reply) and len(reply.rows) == 1
    assert list(db.iterdump()) == before
    with pytest.raises(PermissionDenied):
        panels.preview(ctx(db, now), "morning")
