"""아침/저녁 브리핑.

브리핑은 DB 데이터와 고정 템플릿으로만 만든다. AI가 쓴 글을 그대로 게시하지 않는다
(제목은 AI가 제안한 값일 수 있지만 멘션/마크다운을 무력화해 한 줄로 넣는다).

브리핑 하나는 메시지 하나다: 한 줄 요약 + embed 최대 세 개 + 버튼 한 줄. 마지막 embed의 꼬리말
끝줄에 `박봉팔 브리핑 <run_key>` 표식을 넣는다. 게시 직후 기록 전에 봇이 죽어도, 다시 게시하기 전에
출력 채널의 최근 메시지에서 이 표식을 찾아 다시 올리지 않는다. 예전 브리핑의 본문 표식
(`-# 박봉팔 브리핑 <run_key> (i/n)`)도 알아본다.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import discord

from bongpal import collector, render, tasks, ui
from bongpal.timeutil import iso

FAILURE_NOTICE = "오늘 분석 중 문제가 있었어요. `/status`로 확인해 주세요."
GENERIC_FAILURE_TEXT = "⚠️ " + FAILURE_NOTICE
MARKER_PREFIX = "박봉팔 브리핑 "
OLD_MARKER_PREFIX = "-# " + MARKER_PREFIX
PREVIEW_FOOTER = "미리보기 · 나만 볼 수 있어요"
MAX_ITEMS = 5
KINDS = {"morning": ("☀️", "아침"), "evening": ("🌙", "저녁")}


@dataclass
class Briefing:
    message: ui.Reply
    announced_source_ids: list[str] = field(default_factory=list)


@dataclass
class PostedMessage:
    """출력 채널에 이미 올라간 봇 메시지에서 표식 확인에 필요한 부분."""

    content: str = ""
    footers: list[str] = field(default_factory=list)


def marker(run_key: str) -> str:
    return f"{MARKER_PREFIX}{run_key}"


def buttons() -> list[list[ui.Button] | ui.Select]:
    return [
        [
            ui.Button("내 업무", "bongpal:brief:my", "primary"),
            ui.Button("전체 업무", "bongpal:brief:all"),
            ui.Button("완료 처리", "bongpal:brief:done", "success"),
            ui.Button("업무 추가", "bongpal:brief:add"),
        ]
    ]


def last_post_time(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        "SELECT MAX(finished_at) FROM run_log WHERE stage = 'post' AND status = 'OK'"
    ).fetchone()
    return row[0] if row and row[0] else None


def _local_day_bounds(day: date, tz: ZoneInfo) -> tuple[str, str]:
    start = datetime(day.year, day.month, day.day, tzinfo=tz)
    return iso(start), iso(start + timedelta(days=1))


def _notices(conn: sqlite3.Connection, analysis_failed: bool) -> tuple[list[str], list[str]]:
    """작은 안내 줄(새 채널, 분석 실패)과 안내한 수집 단위 ID."""
    lines = []
    new_channels = collector.pending_announcements(conn)
    if new_channels:
        shown = ", ".join(f"#{render.safe(r['name'], 25)}" for r in new_channels[:MAX_ITEMS])
        rest = len(new_channels) - MAX_ITEMS
        lines.append(f"-# 🆕 새로 모으는 채널: {shown}" + (f" 외 {rest}개" if rest > 0 else ""))
    if analysis_failed:
        lines.append("-# ⚠️ " + FAILURE_NOTICE)
    return lines, [r["id"] for r in new_channels]


def build(
    kind: str,
    conn: sqlite3.Connection,
    guild_id: str,
    now: datetime,
    tz_name: str,
    footer: str,
    *,
    analysis_failed: bool = False,
) -> Briefing:
    """`footer`는 게시할 때 `marker(run_key)`, 미리보기는 `PREVIEW_FOOTER`다. DB는 읽기만 한다."""
    tz = ZoneInfo(tz_name)
    today = now.astimezone(tz).date()
    t = today.isoformat()
    tomorrow = (today + timedelta(days=1)).isoformat()
    morning = kind == "morning"

    # 마감일 순 정렬이라 지난 것 → 오늘 → 다가오는 것 순서가 된다.
    open_tasks = tasks.list_tasks(conn)
    until = (today + timedelta(days=3)).isoformat() if morning else tomorrow
    urgent = [x for x in open_tasks if x.due_date and x.due_date <= until]
    today_events = tasks.list_events(conn, t, t)
    events = tasks.list_events(conn, t if morning else tomorrow, tomorrow)

    start, end = _local_day_bounds(today, tz)
    if morning:
        start = last_post_time(conn) or iso(now - timedelta(hours=12))
        end = iso(now + timedelta(seconds=1))  # 같은 초에 방금 반영한 업무도 센다
    new = [x for x in tasks.tasks_created_between(conn, start, end) if x.is_open]
    counts = (
        f"진행 중 {sum(x.status == 'IN_PROGRESS' for x in open_tasks)}"
        f" · 새 업무 {len(new)}"
        f" · 담당자 없음 {sum(not x.assignees for x in open_tasks)}"
        f" · 검토 대기 {tasks.pending_proposal_count(conn)}"
    )

    embeds: list[discord.Embed] = []

    def section(title: str, color: int, items: list[str]) -> None:
        if items:
            body = render.fit_items(items, max_items=MAX_ITEMS)
            embeds.append(discord.Embed(title=title, color=color, description=body))

    def task_items(items: list[tasks.Task], label: str | None = None) -> list[str]:
        return [render.task_item(conn, guild_id, x, today, label=label) for x in items]

    event_items = [render.event_item(conn, guild_id, e, today) for e in events]
    if morning:
        section("지금 챙길 일", ui.RED, task_items(urgent))
        section("일정", ui.BLUE, event_items)
    else:
        done = tasks.tasks_completed_between(conn, start, end)
        section("오늘 끝낸 일", ui.GREEN, task_items(done, "완료"))
        section("내일까지 할 일", ui.RED, task_items(urgent))
        section("내일 일정", ui.BLUE, event_items)

    footer_lines = [footer]
    if not embeds:
        text = (
            "급한 업무와 일정이 없어요. 좋은 하루 보내세요!"
            if morning
            else "내일까지 급한 업무와 일정이 없어요. 오늘도 고생했어요!"
        )
        embeds.append(discord.Embed(color=ui.GREEN, description=text))
        footer_lines.insert(0, counts)
    elif morning:
        embeds.append(discord.Embed(title="진행 상황", color=ui.GRAY, description=counts))
    else:
        footer_lines.insert(0, counts)

    notices, announced = _notices(conn, analysis_failed)
    last = embeds[-1]
    last.description = "\n".join([last.description or "", *notices])
    last.set_footer(text="\n".join(footer_lines))

    icon, name = KINDS[kind]
    content = (
        f"{icon} **{name} 브리핑** {today.month}/{today.day}({render.WEEKDAYS[today.weekday()]})"
        f" · 급한 업무 {len(urgent)}건 · 오늘 일정 {len(today_events)}건"
    )
    return Briefing(ui.Reply(content, embeds=embeds, rows=buttons()), announced)


def failure_message(run_key: str) -> ui.Reply:
    """오류 내용 없는 일반 안내. 표식이 있어 같은 실행에서 두 번 올리지 않는다."""
    embed = discord.Embed(color=ui.GRAY, description=GENERIC_FAILURE_TEXT)
    embed.set_footer(text=marker(run_key))
    return ui.Reply(embeds=[embed])


def is_posted(recent: list[PostedMessage], run_key: str) -> bool:
    """최근 봇 메시지에 이번 브리핑이 있는지 본다(embed 꼬리말 표식과 예전 본문 표식)."""
    new, old = marker(run_key), f"{OLD_MARKER_PREFIX}{run_key} ("
    for m in recent:
        if any(f.rsplit("\n", 1)[-1] == new for f in m.footers):
            return True
        last = m.content.rsplit("\n", 1)[-1]
        if last.startswith(old) and last.endswith(")"):
            return True
    return False
