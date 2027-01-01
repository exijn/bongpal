"""채널에 올리는 세 가지 메시지의 모양: 일정 카드, 목록, 알림.

DB를 읽기만 한다. 카드마다 `bongpal:status:<번호>`나 `bongpal:reopen:<번호>`가 하나 있고 목록에는
`bongpal:add`가 있어서, Discord에 있는 메시지만 보고도 어느 일정의 카드인지 알 수 있다(`identify`).
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import discord

from bongpal import items, people, render, ui
from bongpal.items import Item
from bongpal.timeutil import iso, parse_iso
from bongpal.ui import Button, Option, Reply, Select

PREFIX = "bongpal"
OLD_BRIEFING = "박봉팔 브리핑 "
REMINDER_MARKER = "박봉팔 알림 "
COLORS = {"TODO": ui.BLUE, "DOING": ui.YELLOW, "DONE": ui.GRAY}
INDEX_BUDGET = 5600  # embed 글자 합계 제한 6000에서 제목과 꼬리말 자리를 뺀 값
EMBED_BUDGET = 3900
MAX_ASK = 5  # 메시지 하나에 넣을 수 있는 선택 메뉴 수


def cid(*parts) -> str:
    return ":".join([PREFIX, *(str(p) for p in parts)])


@dataclass
class View:
    """모양을 만드는 데 필요한 것."""

    conn: sqlite3.Connection
    guild_id: str
    channel_id: str  # 출력 채널
    now: datetime
    tz: str

    @property
    def today(self) -> date:
        return self.now.astimezone(ZoneInfo(self.tz)).date()

    def at(self, value: str) -> str:
        t = parse_iso(value).astimezone(ZoneInfo(self.tz))
        return f"{t.month}/{t.day} {t:%H:%M}"

    def card_link(self, item_id: int) -> str | None:
        row = self.conn.execute(
            "SELECT message_id FROM cards WHERE item_id = ?", (item_id,)
        ).fetchone()
        return render.channel_link(self.guild_id, self.channel_id, row[0]) if row else None

    def who(self, actor_type: str, actor_id: str) -> str:
        """변경한 사람 이름(마크다운이 적용되지 않는 글)."""
        if actor_type == "ai":
            return "AI"
        if actor_type == "system":
            return "자동"
        row = self.conn.execute(
            "SELECT name FROM members WHERE user_id = ?", (actor_id,)
        ).fetchone()
        return render.plain(people.real_name(row[0]), 20) if row else "구성원"


@dataclass
class Posted:
    """출력 채널에 있는 봇 메시지 하나."""

    id: str
    content: str
    footers: list[str]
    custom_ids: list[str]


def identify(m: Posted) -> tuple[str, int]:
    """('card', 번호) | ('index', 0) | ('old', 0) 예전 브리핑 | ('other', 0)"""
    for c in m.custom_ids:
        if found := re.fullmatch(rf"{PREFIX}:(?:status|reopen):(\d+)", c, re.ASCII):
            return "card", int(found[1])
        if c == cid("add"):
            return "index", 0
    if OLD_BRIEFING in m.content or any(OLD_BRIEFING in f for f in m.footers):
        return "old", 0
    return "other", 0


# --- 카드 -------------------------------------------------------------------------


def department_name(conn: sqlite3.Connection, role_id: str | None) -> str:
    name = people.departments(conn, include_removed=True).get(role_id or "")
    return render.safe(name, 40) if name else "미확인"


def status_options(current: str) -> list[Option]:
    return [Option(label, s, default=s == current) for s, label in render.STATUS_LABELS.items()]


def last_edit(v: View, item_id: int) -> str:
    row = items.history(v.conn, item_id)[0]
    verb = "등록" if row["action"] == "create" else "수정"
    return f"{v.at(row['at'])} {v.who(row['actor_type'], row['actor_id'])} {verb}"


def facts(v: View, item: Item) -> str:
    due = render.when(item.date, item.time)
    if item.date and item.is_open:
        due += f" · **{render.due_label(item.date, v.today)}**"
    return "\n".join(
        [
            f"📅 {due}",
            f"👤 담당 {render.names(item.assignees)}",
            f"🏷️ 부서 {department_name(v.conn, item.department)}",
        ]
    )


def card(v: View, item: Item) -> Reply:
    if item.status == "DONE":
        # 끝난 일정은 회색 한 줄. 다시 열 수 있다.
        who = f" · {render.names(item.assignees)}" if item.assignees else ""
        day = f" · {render.long_date(item.date)}" if item.date else ""
        line = f"✅ ~~{render.safe(item.title, 80)}~~{day}{who}"
        return Reply(
            embeds=[discord.Embed(color=COLORS["DONE"], description=line)],
            rows=[[Button("다시 열기", cid("reopen", item.id))]],
        )
    embed = discord.Embed(
        title=render.safe(item.title, 110), color=COLORS[item.status], description=facts(v, item)
    )
    embed.set_footer(text=last_edit(v, item.id))
    buttons = [
        Button("수정", cid("edit", item.id), "primary"),
        Button("변경 기록", cid("history", item.id)),
    ]
    links = (render.message_link(v.conn, v.guild_id, m) for m in item.source_message_ids)
    if source := next((x for x in links if x), None):
        buttons.append(Button("원본 보기", url=source))
    return Reply(
        embeds=[embed],
        rows=[Select(cid("status", item.id), "상태", status_options(item.status)), buttons],
    )


# --- 목록 -------------------------------------------------------------------------


def item_line(v: View, item: Item, limit: int = 40) -> str:
    """`내일` 1/2(토) [제목](카드) · 담당자"""
    label = f"`{render.due_label(item.date, v.today)}`"
    day = f" {render.when(item.date, item.time)}" if item.date else ""
    state = " · 진행 중" if item.status == "DOING" else ""
    title = render.link(item.title, v.card_link(item.id), limit)
    return f"{label}{day} {title} · {render.names(item.assignees)}{state}"


def index(v: View) -> Reply:
    found = items.list_items(v.conn)
    buttons = [Button("일정 추가", cid("add"), "success")]
    if not found:
        embed = discord.Embed(title="일정 목록", color=ui.GREEN, description="남은 일정이 없어요.")
        return Reply(embeds=[embed], rows=[buttons])
    chunks: list[list[str]] = [[]]
    used = chunk = shown = 0
    for item in found:
        line = item_line(v, item)
        size = render.size(line) + 1
        if used + size > INDEX_BUDGET:
            break
        if chunk + size > EMBED_BUDGET:
            chunks.append([])
            chunk = 0
        chunks[-1].append(line)
        used, chunk, shown = used + size, chunk + size, shown + 1
    embeds = [discord.Embed(color=ui.BLUE, description="\n".join(c)) for c in chunks]
    embeds[0].title = f"일정 목록 {len(found)}건"
    footer = "제목을 누르면 카드로 이동해요"
    if shown < len(found):
        footer = f"외 {len(found) - shown}건은 전체 보기에 있어요"
        buttons.append(Button("전체 보기", cid("list", "all", 0, "new")))
    embeds[-1].set_footer(text=footer)
    return Reply(embeds=embeds, rows=[buttons])


# --- 알림 -------------------------------------------------------------------------

REMINDER_DAYS = {"D1": 1, "D3": 3, "AFTER": -1}
REMINDER_TITLES = {"D1": "내일이에요", "D3": "3일 남았어요", "AFTER": "어제까지였어요. 끝났나요?"}


def due_reminders(conn: sqlite3.Connection, today: date) -> dict[str, list[Item]]:
    """오늘 알릴 일정. 일정, 날짜, 종류마다 한 번이라 날짜가 바뀌면 새 날짜로 다시 알린다."""
    sent = {(r[0], r[1], r[2]) for r in conn.execute("SELECT item_id, date, kind FROM reminders")}
    found = items.list_items(conn)
    out = {}
    for kind, days in REMINDER_DAYS.items():
        day = (today + timedelta(days=days)).isoformat()
        due = [i for i in found if i.date == day and (i.id, day, kind) not in sent]
        if due:
            out[kind] = due
    return out


def record_reminders(conn: sqlite3.Connection, due: dict[str, list[Item]], now: datetime) -> None:
    conn.executemany(
        "INSERT OR IGNORE INTO reminders (item_id, date, kind, sent_at) VALUES (?, ?, ?, ?)",
        [(i.id, i.date, kind, iso(now)) for kind, found in due.items() for i in found],
    )


def reminder(v: View, due: dict[str, list[Item]]) -> Reply:
    embeds = []
    for kind, found in due.items():
        lines = [
            f"{render.link(i.title, v.card_link(i.id), 40)}"
            f"{' ' + i.time if i.time else ''} · {render.names(i.assignees)}"
            for i in found
        ]
        embeds.append(
            discord.Embed(
                title=REMINDER_TITLES[kind],
                color=ui.RED if kind == "D1" else ui.GRAY if kind == "AFTER" else ui.BLUE,
                description=render.fit_lines(lines, 1800),
            )
        )
    embeds[-1].set_footer(text=f"{REMINDER_MARKER}{v.today.isoformat()}")
    rows = [
        Select(
            cid("ask", i.id),
            render.plain(f"{i.title} · 끝났나요?", 140),
            [Option(label, s) for s, label in render.STATUS_LABELS.items()],
        )
        for i in due.get("AFTER", [])[:MAX_ASK]
    ]
    return Reply("⏰ **일정 알림** " + render.long_date(v.today.isoformat()), embeds, rows)
