"""명령어 응답과 브리핑에 쓰는 표시 도구.

AI나 사용자가 쓴 글(제목, 이름)은 멘션과 마크다운을 무력화해서 넣는다. 그래도 게시할 때는 항상
`AllowedMentions.none()`을 함께 쓴다(이중 방어).
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date

from bongpal.tasks import Event, Task

DISCORD_LIMIT = 2000
STATUS_LABELS = {
    "PENDING": "대기",
    "IN_PROGRESS": "진행 중",
    "BLOCKED": "막힘",
    "COMPLETED": "완료",
    "CANCELLED": "취소",
    "SCHEDULED": "예정",
}

ZWSP = chr(0x200B)  # 폭 없는 공백
_MARKDOWN_RE = re.compile(r"([\\*_`~|\[\]()])")  # 강조, 코드, 스포일러, 링크


def safe(text: str, limit: int = 120) -> str:
    """사용자/AI가 쓴 짧은 글을 한 줄로 안전하게 만든다."""
    text = " ".join((text or "").split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    # @everyone, @here, <@id>, <@&id>는 "@" 뒤에, <#id>는 "#" 뒤에 폭 없는 공백을 넣는다.
    text = text.replace("@", "@" + ZWSP).replace("<#", "<#" + ZWSP)
    text = _MARKDOWN_RE.sub(r"\\\1", text)
    return text


def message_link(conn: sqlite3.Connection, guild_id: str, message_id: str) -> str | None:
    row = conn.execute("SELECT source_id FROM messages WHERE id = ?", (message_id,)).fetchone()
    if row is None:
        return None
    return f"https://discord.com/channels/{guild_id}/{row['source_id']}/{message_id}"


def _short_date(value: str) -> str:
    d = date.fromisoformat(value)
    return f"{d.month}/{d.day}"


def task_line(
    conn: sqlite3.Connection, guild_id: str, task: Task, today: date | None = None
) -> str:
    parts = [f"`#{task.id}` {safe(task.title)}"]
    if task.status != "PENDING":
        parts.append(STATUS_LABELS.get(task.status, task.status))
    if task.due_date:
        label = f"마감 {_short_date(task.due_date)}"
        if today and task.is_open and date.fromisoformat(task.due_date) < today:
            label += " (지남)"
        parts.append(label)
    if task.assignees:
        parts.append("담당 " + ", ".join(safe(name, 30) for _, name in task.assignees))
    links = [message_link(conn, guild_id, m) for m in task.source_message_ids]
    links = [link for link in links if link]
    if links:
        parts.append(f"[원본](<{links[0]}>)")
    elif task.origin == "MANUAL":
        parts.append("수동 등록")
    return " · ".join(parts)


def event_line(conn: sqlite3.Connection, guild_id: str, event: Event) -> str:
    when = _short_date(event.start_date)
    if event.start_time:
        when += f" {event.start_time}"
    parts = [f"`일정 #{event.id}` {when} {safe(event.title)}"]
    links = [message_link(conn, guild_id, m) for m in event.source_message_ids]
    links = [link for link in links if link]
    if links:
        parts.append(f"[원본](<{links[0]}>)")
    return " · ".join(parts)


def fit_lines(lines: list[str], limit: int = DISCORD_LIMIT) -> str:
    """한 메시지에 들어가는 만큼만 넣고 나머지는 "외 N건"으로 줄인다."""
    out: list[str] = []
    used = 0
    for i, line in enumerate(lines):
        rest = len(lines) - i
        tail = f"\n…외 {rest}건"
        if used + len(line) + 1 + len(tail) > limit:
            out.append(tail.strip())
            break
        out.append(line)
        used += len(line) + 1
    return "\n".join(out)


def split_messages(text: str, limit: int = DISCORD_LIMIT) -> list[str]:
    """줄 단위로 나눠 각 조각이 limit을 넘지 않게 한다. 너무 긴 한 줄은 자른다."""
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        if len(line) > limit:
            line = line[: limit - 1] + "…"
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks
