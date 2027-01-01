"""본인에게만 보이는 화면과 버튼. 누를 때마다 handle을 custom_id로 부른다."""

from __future__ import annotations

import pytest

from bongpal import items, panels, people
from bongpal.items import Actor, ItemError, PermissionDenied
from tests.fakes import GUILD_ID, assert_limits, custom_ids, flat

AI = Actor.ai()
ANN = Actor("user", "1", is_member=True)
BEN = Actor("user", "2", is_member=True)
ADMIN = Actor("user", "3", is_admin=True, is_member=True)


@pytest.fixture
def ctx(db, now):
    for uid, name in (("1", "1101 이도윤"), ("2", "1102 박하린"), ("3", "1103 최지아")):
        people.upsert_member(db, uid, name, [], now)
    people.set_department(db, "r1", "홍보부", True)

    def make(actor=ANN) -> panels.Ctx:
        return panels.Ctx(db, GUILD_ID, "out", actor, now, "Asia/Seoul")

    return make


def click(c, custom_id, *values, **fields):
    reply = panels.handle(c, custom_id, list(values), fields)
    if reply is not None:
        assert_limits(reply)
    return reply


def button(reply, label) -> str:
    return next(
        b.custom_id for r in reply.rows if isinstance(r, list) for b in r if label in b.label
    )


def add(db, now, title="포스터", **kw) -> int:
    return items.create(db, title=title, actor=AI, now=now, **kw)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", (None, None)),
        ("1/15", ("2027-01-15", None)),
        ("12/1", ("2026-12-01", None)),
        ("내일", ("2026-12-02", None)),
        ("내일 9:05", ("2026-12-02", "09:05")),
        (" 2027-01-15  16:30 ", ("2027-01-15", "16:30")),
    ],
)
def test_parse_when(ctx, text, expected) -> None:
    assert panels.parse_when(text, ctx().today) == expected


@pytest.mark.parametrize("text", ["2/30", "언젠가", "16:30", "1/15 4시", "1/15 25:00", "13/1"])
def test_parse_when_errors_are_clear(ctx, text) -> None:
    with pytest.raises(ItemError):
        panels.parse_when(text, ctx().today)


def test_status_menu_on_card_changes_quietly(db, now, ctx) -> None:
    i = add(db, now)
    c = ctx(BEN)  # 담당자가 아니어도 된다
    assert click(c, f"bongpal:status:{i}", "DONE").quiet and c.touched == {i}
    size = len(items.history(db, i))
    assert click(ctx(), f"bongpal:status:{i}", "DONE").quiet  # 두 번 눌러도 기록은 한 번
    assert len(items.history(db, i)) == size
    assert click(ctx(), f"bongpal:status:{i}", "HACK") is None
    items.update(db, i, {"status": "DOING"}, actor=ANN, now=now)
    items.update(db, i, {"status": "DONE"}, actor=ANN, now=now)
    for _ in range(2):  # 다시 열기를 두 번 눌러도 끝나기 전 상태 그대로다
        click(ctx(), f"bongpal:reopen:{i}")
        assert items.get(db, i).status == "DOING"


def test_outsider_is_refused_everywhere(db, now, ctx) -> None:
    i = add(db, now)
    out = Actor("user", "9")
    base = items.last_log_id(db, i)
    for custom_id, values in (
        (f"bongpal:status:{i}", ["DONE"]),
        (f"bongpal:drop:{i}", []),
        (f"bongpal:who:{i}:{base}", ["1"]),
        (f"bongpal:dept:{i}:{base}", ["r1"]),
    ):
        with pytest.raises(PermissionDenied):
            panels.handle(ctx(out), custom_id, values, {})
    with pytest.raises(PermissionDenied):
        panels.handle(ctx(out), "bongpal:new", [], {"title": "x"})
    assert len(items.history(db, i)) == 1 and len(items.list_items(db)) == 1


def test_edit_panel_changes_people_and_department(db, now, ctx) -> None:
    i = add(db, now)
    panel = click(ctx(), f"bongpal:edit:{i}")
    assert not panel.edit  # 카드를 누르면 새 메시지로 답한다
    who, dept, _ = panel.rows
    after = click(ctx(), who.custom_id, "2", "1")
    assert after.edit and "박하린, 이도윤" in flat(after)
    assert set(after.rows[0].user_ids) == {"1", "2"}
    # 같은 화면에서 이어서 다른 항목을 고쳐도 된다.
    assert "홍보부" in flat(click(ctx(), dept.custom_id, "r1"))
    fresh = click(ctx(), f"bongpal:edit:{i}")
    assert "부서 미확인" in flat(click(ctx(), fresh.rows[1].custom_id, "none"))
    cleared = click(ctx(), click(ctx(), f"bongpal:edit:{i}").rows[0].custom_id)
    assert items.get(db, i).assignees == [] and "담당 미확인" in flat(cleared)
    assert "학생회 구성원만" in flat(click(ctx(), cleared.rows[0].custom_id, "999"))
    assert "없는 부서" in flat(click(ctx(), cleared.rows[1].custom_id, "r9"))


def test_old_panel_cannot_overwrite_newer_value(db, now, ctx) -> None:
    i = add(db, now)
    ann, ben = click(ctx(), f"bongpal:edit:{i}"), click(ctx(BEN), f"bongpal:edit:{i}")
    click(ctx(), ann.rows[0].custom_id, "1")
    reply = click(ctx(BEN), ben.rows[0].custom_id, "2")
    assert "덮어쓰지 않았어요" in reply.text and "이도윤" in flat(reply)
    assert [u for u, _ in items.get(db, i).assignees] == ["1"]
    assert "박하린" in flat(click(ctx(BEN), reply.rows[0].custom_id, "2"))  # 새 화면에서는 된다


def test_text_modal_changes_only_what_the_user_typed(db, now, ctx) -> None:
    i = add(db, now, date="2026-12-05", time="16:30")
    opened = click(ctx(), f"bongpal:text:{i}").modal
    assert [x.value for x in opened.inputs] == ["포스터", "2026-12-05 16:30"]
    items.update(db, i, {"title": "현수막"}, actor=BEN, now=now)  # 창이 열린 사이에 바뀌었다
    click(ctx(), opened.custom_id, title="포스터", when="12/7")
    got = items.get(db, i)
    assert (got.title, got.date, got.time) == ("현수막", "2026-12-07", None)
    reply = click(ctx(), opened.custom_id, title="배너", when="2026-12-05 16:30")
    assert "덮어쓰지 않았어요" in reply.text and items.get(db, i).title == "현수막"
    again = click(ctx(), f"bongpal:text:{i}").modal.custom_id
    assert "고치지 않았어요" in click(ctx(), again, title="현수막", when="언젠가").text
    assert "고치지 않았어요" in click(ctx(), again, title=" ", when="2026-12-07").text
    size = len(items.history(db, i))
    click(ctx(), again, title="현수막", when="2026-12-07")  # 그대로 내면 아무것도 안 바뀐다
    assert len(items.history(db, i)) == size


def test_add_flow(db, now, ctx) -> None:
    modal = click(ctx(), "bongpal:add").modal
    assert [x.required for x in modal.inputs] == [True, False]
    c = ctx()
    reply = click(c, modal.custom_id, title="현수막", when="1/15 10:00")
    [item] = items.list_items(db)
    assert (item.title, item.date, item.time, item.origin) == (
        "현수막", "2027-01-15", "10:00", "MANUAL",
    )  # fmt: skip
    assert c.touched == {item.id} and not reply.edit and "추가했어요" in reply.text
    bad = click(ctx(), modal.custom_id, title="x", when="2/30")
    assert "등록하지 않았어요" in bad.text and custom_ids(bad) == ["bongpal:add"]
    assert len(items.list_items(db)) == 1


def test_not_an_item_then_undo(db, now, ctx) -> None:
    i = add(db, now)
    reply = click(ctx(), f"bongpal:drop:{i}")
    assert flat(click(ctx(), f"bongpal:drop:{i}")) == flat(reply)  # 두 번 눌러도 같은 화면
    with pytest.raises(ItemError):
        click(ctx(), f"bongpal:status:{i}", "DONE")  # 아직 남아 있는 카드를 눌렀다
    c = ctx(BEN)
    assert "되돌렸어요" in click(c, button(reply, "되돌리기")).text
    assert items.get(db, i).hidden is None and c.touched == {i}


def test_history_shows_changes_and_reverts_per_field(db, now, ctx) -> None:
    i = add(db, now, date="2026-12-05")
    items.update(db, i, {"date": "2026-12-06", "title": "현수막"}, actor=ANN, now=now)
    items.update(db, i, {"assignees": [("2", "1102 박하린")]}, actor=BEN, now=now)
    reply = click(ctx(), f"bongpal:history:{i}")
    text = flat(reply)
    assert "**이도윤** 날짜 12/5(토) → 12/6(일)" in text
    assert "**박하린** 담당자 미확인 → 박하린" in text and "**AI** 등록" in text
    undo_date = button(reply, "날짜")
    assert "되돌렸어요" in click(ctx(BEN), undo_date).text
    assert items.get(db, i).date == "2026-12-05"
    assert "되돌릴 수 없어요" in click(ctx(), undo_date).text
    for n in range(40):
        items.update(db, i, {"title": "긴제목" * 30 + str(n)}, actor=ANN, now=now)
    assert "외" in flat(click(ctx(), f"bongpal:history:{i}"))


def test_lists_page_and_open(db, now, ctx) -> None:
    assert "맡은 일정이 없어요" in flat(panels.item_list(ctx(), "my"))
    for n in range(23):
        add(db, now, f"일정 {n:02d}", assignees=[("1", "1101 이도윤")] if n % 2 else [])
    first = panels.item_list(ctx(), "all")
    assert_limits(first)
    assert first.embeds[0].footer.text == "1/3쪽" and len(first.rows[0].options) == 10
    last = click(ctx(), "bongpal:list:all:9")
    assert last.embeds[0].footer.text == "3/3쪽" and len(last.rows[0].options) == 3
    assert "11건" in flat(panels.item_list(ctx(), "my"))
    opened = click(ctx(), "bongpal:open", first.rows[0].options[0].value)
    assert opened.edit and "일정 00" in flat(opened)
    assert not click(ctx(), "bongpal:list:all:0:new").edit


def test_log_is_admin_only_and_restores(db, now, ctx) -> None:
    ids = [add(db, now, f"일정 {n}") for n in range(12)]
    items.update(db, ids[0], {"hidden": "NOT_ITEM"}, actor=ANN, now=now)
    with pytest.raises(PermissionDenied):
        panels.log(ctx())
    with pytest.raises(PermissionDenied):
        click(ctx(), f"bongpal:restore:{ids[0]}:0")
    page = panels.log(ctx(ADMIN))
    assert_limits(page)
    assert "일정 아님" in flat(page) and "일정 0" in flat(page)
    c = ctx(ADMIN)
    assert "되살렸어요" in click(c, button(page, "되살리기")).text
    assert items.get(db, ids[0]).hidden is None and c.touched == {ids[0]}
    assert "2쪽" in flat(click(ctx(ADMIN), "bongpal:log:1"))


def test_review_one_by_one(db, now, ctx) -> None:
    i = add(db, now, date="2026-12-05")
    pids = [
        items.create_proposal(
            db, kind="update", target_id=i, proposed={"date": "2026-12-08"}, reason="미뤄짐",
            source_message_ids=[], dedupe_key="a", now=now,
        ),
        items.create_proposal(
            db, kind="create", proposed={"title": "새 일", "assignees": [["1", "1101 이도윤"]]},
            source_message_ids=[], dedupe_key="b", now=now,
        ),
    ]  # fmt: skip
    with pytest.raises(PermissionDenied):
        panels.review(ctx())
    with pytest.raises(PermissionDenied):
        click(ctx(), f"bongpal:review:approve:{pids[0]}")
    reply = panels.review(ctx(ADMIN))
    assert "12/5(토) → **12/8(화)**" in flat(reply) and "남은 제안 2건" in flat(reply)
    c = ctx(ADMIN)
    assert "반영했어요" in flat(click(c, button(reply, "승인"))) and c.touched == {i}
    twice = ctx(ADMIN)
    assert "이미 처리된" in flat(click(twice, button(reply, "승인"))) and not twice.touched
    nxt = click(ctx(ADMIN), f"bongpal:review:next:{pids[0]}")
    assert "이도윤" in flat(nxt)
    made = ctx(ADMIN)
    click(made, button(nxt, "승인"))
    assert len(made.touched) == 1 and len(items.list_items(db)) == 2
    assert "검토할 제안이 없어요" in flat(panels.review(ctx(ADMIN)))


@pytest.mark.parametrize("kind", ["index", "cards", "reminder"])
def test_preview_is_admin_only_and_changes_nothing(db, now, ctx, kind) -> None:
    with pytest.raises(PermissionDenied):
        panels.preview(ctx(), kind)
    assert "미리보기" in flat(panels.preview(ctx(ADMIN), kind))
    for n in range(30):
        add(db, now, f"{n}" + "가" * 150, date="2026-12-03")
    before = list(db.iterdump())
    reply = panels.preview(ctx(ADMIN), kind)
    assert_limits(reply)
    assert reply.rows == [] and "가가" in flat(reply) and list(db.iterdump()) == before


def test_status_page(db, now, ctx) -> None:
    with pytest.raises(PermissionDenied):
        panels.status(ctx(), None)
    db.execute(
        "INSERT INTO run_log (run_key, stage, status, started_at, error) VALUES"
        " ('2026-12-01:morning', 'people', 'FAILED', '2026-11-30T22:30:00+00:00', 'MEMBERS'),"
        " ('start:x', 'board', 'OK', '2026-11-30T22:30:00+00:00', NULL),"
        " ('2026-11-30:evening', 'post', 'OK', '2026-11-30T12:30:00+00:00', NULL)"
    )
    text = flat(panels.status(ctx(ADMIN), None))
    assert "구성원 오류: MEMBERS" in text and "시작 · 카드 ✅" in text and "게시 ✅" in text


def test_unknown_ids_are_ignored(ctx) -> None:
    for bad in ("other:x", "bongpal:old:1", "bongpal:edit:abc", "bongpal:list:zzz:0", "bongpal:"):
        assert panels.handle(ctx(), bad, [], {}) is None
