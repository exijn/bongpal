"""T9 브리핑 테스트."""

from __future__ import annotations

from datetime import timedelta

from bongpal import briefing, collector, tasks
from bongpal.tasks import Actor

GUILD = "1000"
AI = Actor.ai()
ADMIN = Actor("user", "u-admin", is_admin=True, is_member=True)
KEY = "2026-12-01:morning"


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


def _text(b: briefing.Briefing) -> str:
    return "\n".join(b.chunks)


def test_morning_sections_and_links(db, now) -> None:
    _msg(db, "m1")
    since = (now - timedelta(hours=12)).isoformat()
    tasks.create_task(
        db,
        title="오늘 마감 업무",
        due_date="2026-12-01",
        source_message_ids=["m1"],
        actor=AI,
        now=now,
    )
    tasks.create_task(db, title="곧 마감", due_date="2026-12-03", actor=AI, now=now)
    tasks.create_task(
        db, title="지난 업무", due_date="2026-11-28", actor=AI, now=now - timedelta(days=5)
    )
    tasks.create_event(
        db,
        title="오늘 행사",
        start_date="2026-12-01",
        start_time="16:00",
        source_message_ids=["m1"],
        actor=AI,
        now=now,
    )
    tasks.create_proposal(
        db,
        item_type="task",
        kind="create",
        proposed={"title": "비밀스러운 검토 내용", "assignees": []},
        source_message_ids=[],
        dedupe_key="k",
        now=now,
    )

    b = briefing.build_morning(db, GUILD, now, "Asia/Seoul", KEY, new_since=since)
    text = _text(b)

    assert "아침 브리핑** 12/1(화)" in text
    for needle in (
        "오늘 일정",
        "오늘 행사",
        "오늘 마감 업무",
        "3일 안에 마감",
        "곧 마감",
        "기한 지난 업무",
        "지난 업무",
        "새 업무",
        "검토 대기** 1건",
    ):
        assert needle in text, needle
    assert "비밀스러운 검토 내용" not in text  # 검토 대기는 건수만
    assert f"https://discord.com/channels/{GUILD}/pub/m1" in text
    # 링크가 있는 줄(근거 있는 업무)은 모두 원본 링크가 있다.
    for line in text.splitlines():
        if "오늘 마감 업무" in line or "오늘 행사" in line:
            assert "[원본](<https://discord.com/channels/" in line


def test_evening_sections(db, now) -> None:
    evening = now + timedelta(hours=9, minutes=30)  # KST 21:30
    a = tasks.create_task(db, title="오늘 만든 업무", actor=AI, now=now)
    b = tasks.create_task(db, title="진행 중 업무", actor=AI, now=now - timedelta(days=2))
    tasks.update_task(db, a, {"status": "COMPLETED"}, actor=ADMIN, now=now)
    tasks.update_task(db, b, {"status": "IN_PROGRESS"}, actor=ADMIN, now=now)
    tasks.create_event(db, title="내일 회의", start_date="2026-12-02", actor=AI, now=now)

    text = _text(briefing.build_evening(db, GUILD, evening, "Asia/Seoul", "2026-12-01:evening"))

    assert "저녁 브리핑** 12/1(화)" in text
    new_part = text.split("**오늘 새 업무**")[1].split("**오늘 완료**")[0]
    assert "오늘 만든 업무" in new_part and "진행 중 업무" not in new_part
    assert "오늘 만든 업무" in text.split("**오늘 완료**")[1].split("**진행 중**")[0]
    assert "진행 중 업무" in text.split("**진행 중**")[1]
    assert "내일 회의" in text.split("**내일 일정**")[1]


def test_long_briefing_is_split_and_every_chunk_has_marker(db, now) -> None:
    for i in range(120):
        tasks.create_task(
            db, title=f"업무 {i} " + "가" * 40, due_date="2026-12-01", actor=AI, now=now
        )
    b = briefing.build_morning(db, GUILD, now, "Asia/Seoul", KEY, new_since=now.isoformat())
    assert len(b.chunks) > 1
    assert all(len(c) <= 2000 for c in b.chunks)
    total = len(b.chunks)
    for i, chunk in enumerate(b.chunks, 1):
        assert chunk.endswith(briefing.marker(KEY, i, total))
    joined = _text(b)
    assert all(f"업무 {i} " in joined for i in range(120))  # 나눠도 빠지는 업무가 없다


def test_mentions_in_titles_do_not_notify(db, now) -> None:
    tasks.create_task(
        db, title="@everyone <@&555> 회의 <#777>", due_date="2026-12-01", actor=AI, now=now
    )
    text = _text(
        briefing.build_morning(db, GUILD, now, "Asia/Seoul", KEY, new_since=now.isoformat())
    )
    assert "@everyone" not in text and "<@&555>" not in text and "<#777>" not in text


def test_new_channel_is_mentioned_once(db, now) -> None:
    _msg(db, "m1", top="newc", name="새채널", announce=1)
    first = briefing.build_morning(db, GUILD, now, "Asia/Seoul", KEY, new_since=now.isoformat())
    assert "새로 수집을 시작한 채널**: #새채널" in _text(first)
    assert first.announced_source_ids == ["newc"]
    collector.mark_announced(db, first.announced_source_ids)  # 게시 성공 후 호출된다
    second = briefing.build_evening(db, GUILD, now, "Asia/Seoul", "2026-12-01:evening")
    assert "새채널" not in _text(second)


def test_analysis_failure_notice_has_no_details(db, now) -> None:
    text = _text(
        briefing.build_morning(
            db, GUILD, now, "Asia/Seoul", KEY, new_since=now.isoformat(), analysis_failed=True
        )
    )
    assert briefing.FAILURE_NOTICE in text
    for detail in ("AUTH", "TIMEOUT", "Traceback", "Error", "codex"):
        assert detail not in text
    assert briefing.GENERIC_FAILURE_TEXT == "⚠️ " + briefing.FAILURE_NOTICE


def test_find_posted_markers() -> None:
    contents = [
        "본문\n" + briefing.marker(KEY, 1, 3),
        "본문\n" + briefing.marker("2026-11-30:evening", 2, 3),
        "본문\n" + briefing.marker(KEY, 3, 3),
        "아무 메시지",
    ]
    assert briefing.find_posted(contents, KEY) == {1, 3}
