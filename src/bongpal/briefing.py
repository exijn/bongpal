"""아침/저녁 브리핑.

브리핑은 DB 데이터와 고정 템플릿으로만 만든다. AI가 쓴 글을 그대로 게시하지 않는다
(제목은 AI가 제안한 값일 수 있지만 멘션/마크다운을 무력화해 한 줄로 넣는다).

각 조각 끝에는 `-# 박봉팔 브리핑 <run_key> (i/n)` 표식을 붙인다. 게시 직후 기록 전에 봇이 죽어도,
다시 게시하기 전에 출력 채널의 최근 메시지에서 이 표식을 찾아 이미 올라간 조각은 다시 올리지 않는다.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from bongpal import collector, render, tasks

FAILURE_NOTICE = "오늘 분석 중 문제가 있었어요. `/status`로 확인해 주세요."
GENERIC_FAILURE_TEXT = "⚠️ " + FAILURE_NOTICE
MARKER_PREFIX = "-# 박봉팔 브리핑 "
MARKER_RESERVE = 60
WEEKDAYS = "월화수목금토일"


@dataclass
class Briefing:
    chunks: list[str]
    announced_source_ids: list[str] = field(default_factory=list)


def marker(run_key: str, index: int, total: int) -> str:
    return f"{MARKER_PREFIX}{run_key} ({index}/{total})"


def _section(title: str, lines: list[str], empty: str | None = "없어요.") -> list[str]:
    if not lines and empty is None:
        return []
    return ["", f"**{title}**" + (f" ({len(lines)})" if lines else ""), *(lines or [empty])]


def _task_lines(conn, guild_id: str, items: list[tasks.Task], today: date) -> list[str]:
    return [f"• {render.task_line(conn, guild_id, t, today)}" for t in items]


def _event_lines(conn, guild_id: str, items: list[tasks.Event]) -> list[str]:
    return [f"• {render.event_line(conn, guild_id, e)}" for e in items]


def _local_day_bounds(day: date, tz: ZoneInfo) -> tuple[str, str]:
    start = datetime(day.year, day.month, day.day, tzinfo=tz)
    end = start + timedelta(days=1)
    return start.astimezone(ZoneInfo("UTC")).isoformat(timespec="seconds"), end.astimezone(
        ZoneInfo("UTC")
    ).isoformat(timespec="seconds")


def _common_tail(conn, analysis_failed: bool) -> tuple[list[str], list[str]]:
    lines: list[str] = []
    count = tasks.pending_proposal_count(conn)
    lines += [
        "",
        f"**검토 대기** {count}건" + (" — 관리자는 `/review`로 확인해 주세요." if count else ""),
    ]
    new_channels = collector.pending_announcements(conn)
    if new_channels:
        names = ", ".join(f"#{render.safe(r['name'], 40)}" for r in new_channels)
        lines += ["", f"**새로 수집을 시작한 채널**: {names}"]
    if analysis_failed:
        lines += ["", "⚠️ " + FAILURE_NOTICE]
    return lines, [r["id"] for r in new_channels]


def _finish(lines: list[str], run_key: str, announced: list[str]) -> Briefing:
    body = render.split_messages("\n".join(lines), limit=render.DISCORD_LIMIT - MARKER_RESERVE)
    total = len(body)
    chunks = [f"{chunk}\n{marker(run_key, i + 1, total)}" for i, chunk in enumerate(body)]
    return Briefing(chunks=chunks, announced_source_ids=announced)


def build_morning(
    conn: sqlite3.Connection,
    guild_id: str,
    now: datetime,
    tz_name: str,
    run_key: str,
    *,
    new_since: str,
    analysis_failed: bool = False,
) -> Briefing:
    """아침: 오늘 일정, 오늘 마감, 3일 내 마감, 기한 지난 업무, 신규 업무,
    검토 대기 건수, 새 채널."""
    tz = ZoneInfo(tz_name)
    today = now.astimezone(tz).date()
    t = today.isoformat()
    open_tasks = tasks.list_tasks(conn)
    soon_end = (today + timedelta(days=3)).isoformat()

    lines = [f"☀️ **아침 브리핑** {today.month}/{today.day}({WEEKDAYS[today.weekday()]})"]
    lines += _section("오늘 일정", _event_lines(conn, guild_id, tasks.list_events(conn, t, t)))
    lines += _section(
        "오늘 마감", _task_lines(conn, guild_id, [x for x in open_tasks if x.due_date == t], today)
    )
    soon = [x for x in open_tasks if x.due_date and t < x.due_date <= soon_end]
    lines += _section("3일 안에 마감", _task_lines(conn, guild_id, soon, today))
    overdue = [x for x in open_tasks if x.due_date and x.due_date < t]
    lines += _section("기한 지난 업무", _task_lines(conn, guild_id, overdue, today), empty=None)
    created = [
        x for x in tasks.tasks_created_between(conn, new_since, now.isoformat()) if x.is_open
    ]
    lines += _section("새 업무", _task_lines(conn, guild_id, created, today))
    tail, announced = _common_tail(conn, analysis_failed)
    return _finish(lines + tail, run_key, announced)


def build_evening(
    conn: sqlite3.Connection,
    guild_id: str,
    now: datetime,
    tz_name: str,
    run_key: str,
    *,
    analysis_failed: bool = False,
) -> Briefing:
    """저녁: 오늘 신규 및 완료, 진행 중, 3일 내 마감, 내일 일정, 검토 대기 건수, 새 채널."""
    tz = ZoneInfo(tz_name)
    today = now.astimezone(tz).date()
    t = today.isoformat()
    start, end = _local_day_bounds(today, tz)
    open_tasks = tasks.list_tasks(conn)

    lines = [f"🌙 **저녁 브리핑** {today.month}/{today.day}({WEEKDAYS[today.weekday()]})"]
    created = tasks.tasks_created_between(conn, start, end)
    lines += _section("오늘 새 업무", _task_lines(conn, guild_id, created, today))
    done = tasks.tasks_completed_between(conn, start, end)
    lines += _section("오늘 완료", _task_lines(conn, guild_id, done, today))
    in_progress = [x for x in open_tasks if x.status == "IN_PROGRESS"]
    lines += _section("진행 중", _task_lines(conn, guild_id, in_progress, today))
    soon_end = (today + timedelta(days=3)).isoformat()
    soon = [x for x in open_tasks if x.due_date and t <= x.due_date <= soon_end]
    lines += _section("3일 안에 마감", _task_lines(conn, guild_id, soon, today))
    tomorrow = (today + timedelta(days=1)).isoformat()
    lines += _section(
        "내일 일정", _event_lines(conn, guild_id, tasks.list_events(conn, tomorrow, tomorrow))
    )
    tail, announced = _common_tail(conn, analysis_failed)
    return _finish(lines + tail, run_key, announced)


def find_posted(recent_contents: list[str], run_key: str) -> set[int]:
    """출력 채널의 최근 봇 메시지 본문에서 이번 브리핑의 이미 게시된 조각 번호를 찾는다."""
    found: set[int] = set()
    prefix = f"{MARKER_PREFIX}{run_key} ("
    for content in recent_contents:
        last = content.rsplit("\n", 1)[-1]
        if last.startswith(prefix) and last.endswith(")"):
            try:
                found.add(int(last[len(prefix) : -1].split("/")[0]))
            except ValueError:
                continue
    return found
