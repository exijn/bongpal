"""카드와 목록을 채널과 맞추기: 제자리 수정, 중복 방지, 재시작, 사라진 카드."""

from __future__ import annotations

import asyncio

import pytest

from bongpal import cards, items
from bongpal.board import Board
from bongpal.items import Actor
from bongpal.ui import Reply
from tests.fakes import GUILD_ID, FakeBoardPort, as_posted, ch, flat

AI = Actor.ai()
ANN = Actor("user", "1", is_member=True)


class Crash(BaseException):
    """프로세스가 강제 종료된 것처럼 except Exception을 지나쳐 빠져나간다."""


@pytest.fixture
def port(db) -> FakeBoardPort:
    return FakeBoardPort(db, [ch("out", "briefing")])


def _board(db, port, now) -> Board:
    return Board(db, port, lambda: cards.View(db, GUILD_ID, "out", now, "Asia/Seoul"))


def _add(db, now, title, **kw) -> int:
    return items.create(db, title=title, actor=AI, now=now, **kw)


def _kinds(port) -> list[tuple[str, int]]:
    return [cards.identify(as_posted(mid, m)) for mid, m in port.messages.items()]


async def test_first_sync_posts_index_then_cards_by_date(db, now, port) -> None:
    undated = _add(db, now, "날짜 없음")
    late = _add(db, now, "나중", date="2026-12-09")
    soon = _add(db, now, "먼저", date="2026-12-02")
    done = _add(db, now, "이미 끝남")
    items.update(db, done, {"status": "DONE"}, actor=ANN, now=now)
    await port.send("out", Reply("예전 브리핑\n-# 박봉팔 브리핑 2026-12-01:morning (1/2)"))
    board = _board(db, port, now)
    await board.sync()
    assert _kinds(port) == [("index", 0), ("card", soon), ("card", late), ("card", undated)]
    index = flat(next(iter(port.messages.values())))
    assert index.count(f"/{GUILD_ID}/out/") == 3  # 목록이 카드로 이어진다

    port.calls.clear()
    await board.sync()
    assert port.calls == []  # 바뀐 것이 없으면 아무것도 보내지 않는다


async def test_changes_edit_in_place(db, now, port) -> None:
    i = _add(db, now, "포스터", date="2026-12-09")
    board = _board(db, port, now)
    await board.sync()
    before = list(port.messages)
    items.update(db, i, {"title": "현수막"}, actor=ANN, now=now)
    await board.request({i})
    items.update(db, i, {"status": "DONE"}, actor=ANN, now=now)
    await board.request({i})
    assert list(port.messages) == before
    index, card = port.texts()
    assert "~~현수막~~" in card and "없어요" in index
    items.update(db, i, {"status": "TODO"}, actor=ANN, now=now)
    await board.request({i})
    assert list(port.messages) == before and "담당" in port.texts()[1]


async def test_not_an_item_removes_card_and_restore_reposts(db, now, port) -> None:
    i = _add(db, now, "농담")
    board = _board(db, port, now)
    await board.sync()
    items.update(db, i, {"hidden": "NOT_ITEM"}, actor=ANN, now=now)
    await board.request({i})
    assert _kinds(port) == [("index", 0)]
    items.update(db, i, {"hidden": None}, actor=ANN, now=now)
    await board.request({i})
    assert _kinds(port) == [("index", 0), ("card", i)]


async def test_missing_open_cards_are_recreated_but_done_ones_are_not(db, now, port) -> None:
    a, b = _add(db, now, "열림"), _add(db, now, "끝남")
    board = _board(db, port, now)
    await board.sync()
    items.update(db, b, {"status": "DONE"}, actor=ANN, now=now)
    await board.request({b})
    port.messages.clear()  # 누가 모두 지웠다
    await board.sync()
    assert _kinds(port) == [("index", 0), ("card", a)]
    port.messages.clear()
    items.update(db, a, {"title": "새 제목"}, actor=ANN, now=now)
    await board.request({a})  # 누른 순간에 알아채도 다시 만든다
    assert sorted(_kinds(port)) == [("card", a), ("index", 0)]


async def test_crash_after_send_does_not_duplicate(db, now, port) -> None:
    ids = [_add(db, now, f"일{n}") for n in range(3)]
    for step in range(4):  # 목록과 카드 세 장을 올리는 단계마다 죽는다
        port.crash_after_send = Crash()
        with pytest.raises(Crash):
            await _board(db, port, now).sync()
        assert len(port.messages) == step + 1
    await _board(db, port, now).sync()  # 재시작
    assert _kinds(port) == [("index", 0), *(("card", i) for i in ids)]


async def test_duplicate_cards_are_cleaned_up(db, now, port) -> None:
    i = _add(db, now, "포스터")
    board = _board(db, port, now)
    await board.sync()
    kept = list(port.messages)
    v = board.view()
    await port.send("out", cards.card(v, items.get(db, i)))
    await port.send("out", cards.index(v))
    await board.sync()
    assert list(port.messages) == kept


async def test_simultaneous_clicks_end_with_db_state(db, now, port) -> None:
    ids = [_add(db, now, f"일{n}") for n in range(4)]
    board = _board(db, port, now)
    await board.sync()
    slow_edit = port.edit

    async def edit(*args):
        await asyncio.sleep(0.01)
        return await slow_edit(*args)

    port.edit = edit
    tasks = []
    for n in range(5):
        for i in ids:
            items.update(db, i, {"title": f"제목 {i}-{n}"}, actor=ANN, now=now)
            tasks.append(board.request({i}))
        await asyncio.sleep(0.005)
    await asyncio.gather(*tasks)
    texts = port.texts()
    assert all(any(f"제목 {i}-4" in t for t in texts[1:]) for i in ids)
    assert all(f"{i}-4" in texts[0] for i in ids) and len(port.messages) == 5


async def test_failed_update_is_repaired_by_next_sync(db, now, port) -> None:
    board = _board(db, port, now)
    await board.sync()
    i = _add(db, now, "새 일정")
    port.fail_sends = 1
    await board.request({i})
    assert len(port.messages) == 1
    await board.sync()
    assert _kinds(port) == [("index", 0), ("card", i)]


async def test_excluded_channel_removes_its_card(db, now, port) -> None:
    db.execute(
        "INSERT INTO sources (id, top_channel_id, kind, name, state, updated_at)"
        " VALUES ('pub', 'pub', 'text', '잡담', 'ACTIVE', 'x')"
    )
    db.execute(
        "INSERT INTO messages (id, source_id, top_channel_id, author_id, author_name, content,"
        " created_at) VALUES ('7', 'pub', 'pub', '1', 'n', 'c', 'x')"
    )
    _add(db, now, "비밀", source_message_ids=["7"])
    board = _board(db, port, now)
    await board.sync()
    db.execute("UPDATE sources SET state = 'EXCLUDED'")
    db.commit()
    await board.sync()
    assert _kinds(port) == [("index", 0)] and "비밀" not in port.texts()[0]
