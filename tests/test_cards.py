"""카드, 목록, 알림의 모양과 Discord 제한."""

from __future__ import annotations

from datetime import timedelta

import pytest

from bongpal import cards, items, people, ui
from bongpal.items import Actor
from tests.fakes import GUILD_ID, as_posted, assert_limits, custom_ids, flat

AI = Actor.ai()
ANN = Actor("user", "1", is_member=True)


@pytest.fixture
def view(db, now) -> cards.View:
    people.upsert_member(db, "1", "1101 이도윤", ["r1"], now)
    people.set_department(db, "r1", "홍보부", True)
    db.execute(
        "INSERT INTO sources (id, top_channel_id, kind, name, state, updated_at)"
        " VALUES ('pub', 'pub', 'text', '잡담', 'ACTIVE', 'x')"
    )
    db.execute(
        "INSERT INTO messages (id, source_id, top_channel_id, author_id, author_name, content,"
        " created_at) VALUES ('7', 'pub', 'pub', '1', 'n', 'c', 'x')"
    )
    db.commit()
    return cards.View(db, GUILD_ID, "out", now, "Asia/Seoul")


def _make(view, title="포스터", **kw) -> items.Item:
    return items.get(view.conn, items.create(view.conn, title=title, actor=AI, now=view.now, **kw))


def test_open_card_shows_everything(view, now) -> None:
    item = _make(
        view,
        date="2026-12-03",
        time="16:30",
        assignees=[("1", "1101 이도윤")],
        source_message_ids=["7"],
    )
    reply = cards.card(view, item)
    assert_limits(reply)
    text = flat(reply)
    assert "12/3(목) 16:30 · **D-2**" in text and "담당 이도윤" in text and "부서 홍보부" in text
    assert "1101" not in text and f"#{item.id}" not in text
    assert "12/1 12:00 AI 등록" in text
    status, buttons = reply.rows
    assert [(o.label, o.default) for o in status.options] == [
        ("시작 전", True),
        ("진행 중", False),
        ("진행 완료", False),
    ]
    assert [b.label for b in buttons] == ["수정", "변경 기록", "원본 보기"]
    assert buttons[2].url == f"https://discord.com/channels/{GUILD_ID}/pub/7"
    assert reply.embeds[0].color.value == ui.BLUE
    items.update(view.conn, item.id, {"status": "DOING"}, actor=ANN, now=now)
    doing = cards.card(view, items.get(view.conn, item.id))
    assert doing.embeds[0].color.value == ui.YELLOW and "이도윤 수정" in flat(doing)


def test_empty_values_and_done_card(view, now) -> None:
    item = _make(view)
    text = flat(cards.card(view, item))
    assert "📅 미정" in text and "담당 미확인" in text and "부서 미확인" in text
    assert len(cards.card(view, item).rows[1]) == 2  # 근거가 없으면 원본 버튼도 없다
    done = items.update(view.conn, item.id, {"status": "DONE"}, actor=ANN, now=now)
    reply = cards.card(view, done)
    assert "\n" not in flat(reply) and "포스터" in flat(reply)
    assert reply.embeds[0].color.value == ui.GRAY
    assert custom_ids(reply) == [f"bongpal:reopen:{item.id}"]


def test_user_text_cannot_mention_or_break_links(view) -> None:
    _make(view, title="@everyone [x](https://evil.test) <@1> **굵게**")
    for reply in (cards.index(view), cards.card(view, items.list_items(view.conn)[0])):
        text = flat(reply)
        assert "@everyone" not in text and "<@1>" not in text and "](https://evil" not in text


def test_index_is_by_date_links_cards_and_fits(view, now) -> None:
    assert "없어요" in flat(cards.index(view))
    late = _make(view, "지난 일", date="2026-11-29")
    _make(view, "날짜 없는 일")
    _make(view, "내일 일", date="2026-12-02")
    view.conn.execute("INSERT INTO cards (item_id, message_id) VALUES (?, '55')", (late.id,))
    view.conn.commit()
    reply = cards.index(view)
    lines = reply.embeds[0].description.split("\n")
    assert ["지난 일" in lines[0], "내일 일" in lines[1], "날짜 없는" in lines[2]] == [True] * 3
    assert f"](https://discord.com/channels/{GUILD_ID}/out/55)" in lines[0]
    assert "2일 지남" in lines[0]
    assert custom_ids(reply) == ["bongpal:add"]
    for i in range(150):
        _make(view, f"{i} " + "가[나]*다*" * 20, date="2026-12-20")
    full = cards.index(view)
    assert_limits(full)
    assert "외" in full.embeds[-1].footer.text
    assert custom_ids(full) == ["bongpal:add", "bongpal:list:all:0:new"]


def test_identify_messages(view, now) -> None:
    item = _make(view)
    assert cards.identify(as_posted("1", cards.card(view, item))) == ("card", item.id)
    done = items.update(view.conn, item.id, {"status": "DONE"}, actor=ANN, now=now)
    assert cards.identify(as_posted("1", cards.card(view, done))) == ("card", item.id)
    assert cards.identify(as_posted("1", cards.index(view))) == ("index", 0)
    old_text = cards.Posted("1", "본문\n-# 박봉팔 브리핑 2026-12-01:morning (1/5)", [], [])
    old_embed = cards.Posted("1", "", ["수치\n박봉팔 브리핑 2026-12-01:evening"], [])
    assert cards.identify(old_text) == cards.identify(old_embed) == ("old", 0)
    _make(view, "어제", date="2026-11-30")
    alarm = cards.reminder(view, cards.due_reminders(view.conn, view.today))
    assert cards.identify(as_posted("1", alarm)) == ("other", 0)


def test_reminders_once_per_date_and_kind(view, now) -> None:
    conn = view.conn
    tomorrow = _make(view, "내일", date="2026-12-02")
    _make(view, "사흘 뒤", date="2026-12-04")
    _make(view, "이틀 뒤", date="2026-12-03")
    _make(view, "오늘", date="2026-12-01")
    over = _make(view, "어제", date="2026-11-30")
    done = _make(view, "끝남", date="2026-12-02")
    items.update(conn, done.id, {"status": "DONE"}, actor=ANN, now=now)

    due = cards.due_reminders(conn, view.today)
    assert {k: [i.title for i in v] for k, v in due.items()} == {
        "D1": ["내일"],
        "D3": ["사흘 뒤"],
        "AFTER": ["어제"],
    }
    reply = cards.reminder(view, due)
    assert_limits(reply)
    assert "끝났나요?" in flat(reply) and custom_ids(reply) == [f"bongpal:ask:{over.id}"]
    cards.record_reminders(conn, due, now)
    conn.commit()
    assert cards.due_reminders(conn, view.today) == {}
    # 날짜가 바뀌면 새 날짜로 다시 알린다. 완료하면 묻지 않는다.
    items.update(conn, tomorrow.id, {"date": "2026-12-05"}, actor=ANN, now=now)
    later = view.today + timedelta(days=3)
    assert [i.title for i in cards.due_reminders(conn, later)["D1"]] == ["내일"]
    items.update(conn, tomorrow.id, {"status": "DONE"}, actor=ANN, now=now)
    assert "D1" not in cards.due_reminders(conn, later)


def test_big_reminder_fits(view) -> None:
    for day in ("2026-12-02", "2026-12-04", "2026-11-30"):
        for i in range(40):
            _make(view, f"{i} " + "긴제목" * 40, date=day)
    assert_limits(cards.reminder(view, cards.due_reminders(view.conn, view.today)))
