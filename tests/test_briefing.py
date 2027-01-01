"""브리핑 모양, 길이 제한, 빈 상태, 게시 표식 테스트."""

from __future__ import annotations

from datetime import date, timedelta

from bongpal import briefing, collector, render, tasks, ui
from bongpal.briefing import PostedMessage
from bongpal.tasks import Actor
from tests.fakes import as_posted, assert_limits, flat

GUILD = "1000"
AI = Actor.ai()
ADMIN = Actor("user", "u-admin", is_admin=True, is_member=True)
KEY = "2026-12-01:morning"
TODAY = date(2026, 12, 1)


def _msg(db, mid: str, top: str = "pub", name: str = "잡담", announce: int = 0) -> None:
    db.execute(
        "INSERT OR IGNORE INTO sources (id, top_channel_id, kind, name, state, announce_pending,"
        " updated_at) VALUES (?, ?, 'text', ?, 'ACTIVE', ?, 'x')",
        (top, top, name, announce),
    )
    db.execute(
        "INSERT INTO messages (id, source_id, top_channel_id, author_id, author_name, content,"
        " created_at) VALUES (?, ?, ?, 'u-a', '가나다', 'x', '2026-11-30T00:00:00+00:00')",
        (mid, top, top),
    )
    db.commit()


def _task(db, now, title, due=None, **kw) -> int:
    return tasks.create_task(db, title=title, due_date=due, actor=AI, now=now, **kw)


def _build(db, now, kind="morning", key=None, **kw) -> ui.Reply:
    footer = briefing.marker(key or f"2026-12-01:{kind}")
    return briefing.build(kind, db, GUILD, now, "Asia/Seoul", footer, **kw).message


def _embed(message, title):
    return next((e for e in message.embeds if e.title == title), None)


def test_morning_layout(db, now) -> None:
    _msg(db, "m1")
    _task(db, now, "곧 마감", "2026-12-03")
    _task(
        db,
        now,
        "오늘 마감",
        "2026-12-01",
        source_message_ids=["m1"],
        assignees=[("u-a", "가나다"), ("u-b", "라마바")],
    )
    _task(db, now, "지난 업무", "2026-11-29")
    _task(db, now, "먼 업무", "2026-12-05")
    _task(db, now, "기한 없는 업무")
    for title, day, at in (
        ("내일 회의", "2026-12-02", None),
        ("오늘 행사", "2026-12-01", "16:30"),
        ("모레 행사", "2026-12-03", None),
    ):
        tasks.create_event(
            db,
            title=title,
            start_date=day,
            start_time=at,
            source_message_ids=["m1"],
            actor=AI,
            now=now,
        )

    m = _build(db, now)

    assert m.text == "☀️ **아침 브리핑** 12/1(화) · 급한 업무 3건 · 오늘 일정 1건"
    assert [(e.title, e.color.value) for e in m.embeds] == [
        ("지금 챙길 일", ui.RED),
        ("일정", ui.BLUE),
        ("진행 상황", ui.GRAY),
    ]
    link = f"https://discord.com/channels/{GUILD}/pub/m1"
    assert m.embeds[0].description.splitlines() == [
        "`2일 지남` 지난 업무",
        "-# 담당자 없음",
        f"`오늘` [오늘 마감]({link})",
        "-# 가나다, 라마바",
        "`D-2` 곧 마감",
        "-# 담당자 없음",
    ]
    assert m.embeds[1].description.splitlines() == [
        f"`오늘 16:30` [오늘 행사]({link})",
        f"`내일` [내일 회의]({link})",
    ]
    assert m.embeds[2].description == "진행 중 0 · 새 업무 5 · 담당자 없음 4 · 검토 대기 0"
    assert m.embeds[2].footer.text == briefing.marker(KEY)
    assert "#1" not in flat(m)  # 내부 번호는 보이지 않는다
    [row] = m.rows
    assert [b.label for b in row] == ["내 업무", "전체 업무", "완료 처리", "업무 추가"]
    assert_limits(m)


def test_evening_layout(db, now) -> None:
    done = _task(db, now, "끝낸 업무", "2026-12-01")
    tasks.update_task(db, done, {"status": "COMPLETED"}, actor=ADMIN, now=now)
    _task(db, now, "내일 마감", "2026-12-02")
    _task(db, now, "모레 마감", "2026-12-03")
    tasks.create_event(db, title="오늘 행사", start_date="2026-12-01", actor=AI, now=now)
    tasks.create_event(db, title="내일 행사", start_date="2026-12-02", actor=AI, now=now)

    m = _build(db, now + timedelta(hours=9, minutes=30), "evening")

    assert m.text == "🌙 **저녁 브리핑** 12/1(화) · 급한 업무 1건 · 오늘 일정 1건"
    assert [(e.title, e.color.value) for e in m.embeds] == [
        ("오늘 끝낸 일", ui.GREEN),
        ("내일까지 할 일", ui.RED),
        ("내일 일정", ui.BLUE),
    ]
    assert "`완료` 끝낸 업무" in m.embeds[0].description
    assert "`내일` 내일 마감" in m.embeds[1].description
    assert m.embeds[2].description == "`내일` 내일 행사"
    assert "모레 마감" not in flat(m)
    assert m.embeds[2].footer.text.splitlines() == [
        "진행 중 0 · 새 업무 2 · 담당자 없음 2 · 검토 대기 0",
        briefing.marker("2026-12-01:evening"),
    ]
    assert_limits(m)


def test_empty_sections_are_hidden_and_quiet_day_is_one_friendly_embed(db, now) -> None:
    _task(db, now, "기한 없는 업무")
    for kind in briefing.KINDS:
        m = _build(db, now, kind)
        [only] = m.embeds
        assert only.title is None and "없어요" in only.description
        assert briefing.is_posted([as_posted(m)], f"2026-12-01:{kind}")
        assert len(m.rows) == 1
    tasks.create_event(db, title="행사", start_date="2026-12-01", actor=AI, now=now)
    assert [e.title for e in _build(db, now).embeds] == ["일정", "진행 상황"]


def test_five_items_then_rest_count(db, now) -> None:
    for i in range(8):
        _task(db, now, f"업무{i}", "2026-12-01")
    body = _build(db, now).embeds[0].description
    assert body.count("`오늘`") == 5 and body.endswith("\n외 3건")


def test_worst_case_stays_within_discord_limits(db, now) -> None:
    evening = now + timedelta(hours=9, minutes=30)
    bad = "[*_`~|\\()]@everyone😀" * 20
    for i in range(30):
        _msg(db, f"9{i:017d}", top=f"8{i:017d}", name=bad, announce=1)
        src = {"source_message_ids": [f"9{i:017d}"]}
        people = [(f"u{j}", bad) for j in range(20)]
        _task(db, now, bad, "2026-12-01", assignees=people, **src)
        done = _task(db, now, bad, assignees=people, **src)
        tasks.update_task(db, done, {"status": "COMPLETED"}, actor=ADMIN, now=now)
        for day in ("2026-12-01", "2026-12-02"):
            tasks.create_event(
                db, title=bad, start_date=day, start_time="16:30", actor=AI, now=now, **src
            )
    for kind in briefing.KINDS:
        m = _build(db, evening, kind, analysis_failed=True)
        assert len(m.embeds) == 3
        assert_limits(m)
        assert "@everyone" not in flat(m)


def test_titles_cannot_mention_or_break_links(db, now) -> None:
    _msg(db, "m1")
    title = "@everyone <@&555> [긴급](https://example.com) <#777>"
    _task(db, now, title, "2026-12-01", source_message_ids=["m1"])
    first = _build(db, now).embeds[0].description.splitlines()[0]
    assert "@everyone" not in first and "<@&555>" not in first and "<#777>" not in first
    assert "https://example.com" not in first
    assert first.count("](") == 1 and first.endswith(
        f"](https://discord.com/channels/{GUILD}/pub/m1)"
    )
    assert "긴급" in first


def test_due_labels() -> None:
    labels = {
        "2026-11-29": "2일 지남",
        "2026-12-01": "오늘",
        "2026-12-02": "내일",
        "2026-12-03": "D-2",
        None: "기한 없음",
    }
    assert {k: render.due_label(k, TODAY) for k in labels} == labels


def test_notices_are_single_small_lines_and_channel_is_announced_once(db, now) -> None:
    _msg(db, "m1", top="newc", name="새채널", announce=1)
    b = briefing.build(
        "morning", db, GUILD, now, "Asia/Seoul", briefing.marker(KEY), analysis_failed=True
    )
    lines = b.message.embeds[-1].description.splitlines()
    assert lines[-2:] == ["-# 🆕 새로 모으는 채널: #새채널", "-# ⚠️ " + briefing.FAILURE_NOTICE]
    assert b.announced_source_ids == ["newc"]
    for detail in ("AUTH", "TIMEOUT", "Traceback", "codex"):
        assert detail not in flat(b.message)
    collector.mark_announced(db, b.announced_source_ids)  # 게시 성공 후 호출된다
    assert "새채널" not in flat(_build(db, now, "evening"))


def test_review_contents_are_counted_not_shown(db, now) -> None:
    _task(db, now, "업무", "2026-12-01")
    tasks.create_proposal(
        db,
        item_type="task",
        kind="create",
        proposed={"title": "비밀스러운 검토 내용", "assignees": []},
        source_message_ids=[],
        dedupe_key="k",
        now=now,
    )
    text = flat(_build(db, now))
    assert "검토 대기 1" in text and "비밀스러운" not in text


def test_is_posted_reads_footer_and_old_text_markers() -> None:
    new = PostedMessage("요약", [f"진행 중 1\n{briefing.marker(KEY)}"])
    old = PostedMessage(f"본문\n-# 박봉팔 브리핑 {KEY} (2/5)")
    assert briefing.is_posted([PostedMessage("아무 메시지"), new], KEY)
    assert briefing.is_posted([old], KEY)
    assert briefing.is_posted([as_posted(briefing.failure_message(KEY))], KEY)
    for m in (new, old):
        assert not briefing.is_posted([m], "2026-12-01:evening")
        assert not briefing.is_posted([m], "2026-12-01:morn")
    assert not briefing.is_posted([PostedMessage("x", [briefing.PREVIEW_FOOTER])], KEY)
    assert not briefing.is_posted([], KEY)
