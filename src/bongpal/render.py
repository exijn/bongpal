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
TITLE_LIMIT = 50
MAX_NAMES = 3
# embed 하나의 목록 글자 수. embed 세 개와 안내, 꼬리말을 더해도 메시지당 6000자를 넘지 않는다.
LIST_BUDGET = 1500
STATUS_LABELS = {
    "PENDING": "대기",
    "IN_PROGRESS": "진행 중",
    "BLOCKED": "막힘",
    "COMPLETED": "완료",
    "CANCELLED": "취소",
    "SCHEDULED": "예정",
}
WEEKDAYS = "월화수목금토일"

ZWSP = chr(0x200B)  # 폭 없는 공백
_MARKDOWN_RE = re.compile(r"([\\*_`~|\[\]()])")  # 강조, 코드, 스포일러, 링크


def size(text: str) -> int:
    """Discord 제한과 견줄 길이. 이모지를 두 글자로 세어 넉넉하게 잡는다."""
    return len(text.encode("utf-16-le")) // 2


def plain(text: str, limit: int) -> str:
    """한 줄로 줄인 글. 마크다운이 적용되지 않는 곳(선택 메뉴, 입력 창)에만 그대로 쓴다."""
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def safe(text: str, limit: int = 120) -> str:
    """사용자/AI가 쓴 짧은 글을 한 줄로 안전하게 만든다."""
    text = plain(text, limit)
    # @everyone, @here, <@id>, <@&id>는 "@" 뒤에, <#id>는 "#" 뒤에 폭 없는 공백을 넣는다.
    text = text.replace("@", "@" + ZWSP).replace("<#", "<#" + ZWSP)
    text = _MARKDOWN_RE.sub(r"\\\1", text)
    return text


def message_link(conn: sqlite3.Connection, guild_id: str, message_id: str) -> str | None:
    row = conn.execute("SELECT source_id FROM messages WHERE id = ?", (message_id,)).fetchone()
    if row is None:
        return None
    return f"https://discord.com/channels/{guild_id}/{row['source_id']}/{message_id}"


def source_link(conn: sqlite3.Connection, guild_id: str, message_ids: list[str]) -> str | None:
    links = (message_link(conn, guild_id, m) for m in message_ids)
    return next((link for link in links if link), None)


def title_link(
    conn: sqlite3.Connection,
    guild_id: str,
    title: str,
    message_ids: list[str],
    limit: int = TITLE_LIMIT,
) -> str:
    """제목을 원본 메시지 링크로 만든다. 근거 메시지가 없으면 제목만."""
    link = source_link(conn, guild_id, message_ids)
    if link is None:
        return safe(title, limit)
    # 링크 글 안의 대괄호와 URL은 링크를 깨뜨리므로 모양이 같은 글자로 바꾼다.
    text = plain(title, limit).replace("[", "［").replace("]", "］")
    text = text.replace("://", ":" + ZWSP + "//")
    return f"[{safe(text, limit + 10)}]({link})"


def long_date(value: str) -> str:
    return f"{value}({WEEKDAYS[date.fromisoformat(value).weekday()]})"


def due_label(due: str | None, today: date) -> str:
    """마감일의 짧은 표시: 2일 지남, 오늘, 내일, D-2, 기한 없음."""
    if due is None:
        return "기한 없음"
    days = (date.fromisoformat(due) - today).days
    if days < 0:
        return f"{-days}일 지남"
    return {0: "오늘", 1: "내일"}.get(days, f"D-{days}")


def day_label(value: str, today: date) -> str:
    d = date.fromisoformat(value)
    return {0: "오늘", 1: "내일"}.get((d - today).days, f"{d.month}/{d.day}")


def names(people: list[tuple[str, str]]) -> str:
    if not people:
        return "담당자 없음"
    shown = ", ".join(safe(name, 20) for _, name in people[:MAX_NAMES])
    rest = len(people) - MAX_NAMES
    return shown + (f" 외 {rest}명" if rest > 0 else "")


def task_item(
    conn: sqlite3.Connection,
    guild_id: str,
    task: Task,
    today: date,
    *,
    label: str | None = None,
    show_status: bool = False,
) -> str:
    """두 줄: `오늘` [제목](원본) / 작은 글씨로 담당자."""
    title = title_link(conn, guild_id, task.title, task.source_message_ids)
    who = names(task.assignees)
    if show_status and task.status != "PENDING":
        who += f" · {STATUS_LABELS.get(task.status, task.status)}"
    return f"`{label or due_label(task.due_date, today)}` {title}\n-# {who}"


def event_item(conn: sqlite3.Connection, guild_id: str, event: Event, today: date) -> str:
    """한 줄: `오늘 16:30` [제목](원본)."""
    when = day_label(event.start_date, today)
    if event.start_time:
        when += f" {event.start_time}"
    title = title_link(conn, guild_id, event.title, event.source_message_ids)
    return f"`{when}` {title}"


def fit_items(items: list[str], *, max_items: int, budget: int = LIST_BUDGET) -> str:
    """개수와 글자 수 안에서 넣고 나머지는 "외 N건"으로 줄인다."""
    out: list[str] = []
    used = 0
    reserve = 20  # "외 N건" 자리
    for item in items[:max_items]:
        if used + size(item) + 1 + reserve > budget:
            break
        out.append(item)
        used += size(item) + 1
    if len(out) < len(items):
        out.append(f"외 {len(items) - len(out)}건")
    return "\n".join(out)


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
