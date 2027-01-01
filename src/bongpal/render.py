"""카드, 목록, 명령 응답에 쓰는 표시 도구.

AI나 사용자가 쓴 글(제목, 이름)은 멘션과 마크다운을 무력화해서 넣는다. 그래도 게시할 때는 항상
`AllowedMentions.none()`을 함께 쓴다(이중 방어).
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date

from bongpal import people

DISCORD_LIMIT = 2000
MAX_NAMES = 5
STATUS_LABELS = {"TODO": "시작 전", "DOING": "진행 중", "DONE": "진행 완료"}
HIDDEN_LABELS = {"NOT_ITEM": "일정 아님", "CANCELLED": "취소"}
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


def channel_link(guild_id: str, channel_id: str, message_id: str) -> str:
    return f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"


def link(title: str, url: str | None, limit: int) -> str:
    """제목을 링크로 만든다. 주소가 없으면 제목만."""
    if url is None:
        return safe(title, limit)
    # 링크 글 안의 대괄호와 URL은 링크를 깨뜨리므로 모양이 같은 글자로 바꾼다.
    text = plain(title, limit).replace("[", "［").replace("]", "］")
    text = text.replace("://", ":" + ZWSP + "//")
    return f"[{safe(text, limit + 10)}]({url})"


def long_date(value: str) -> str:
    d = date.fromisoformat(value)
    return f"{d.month}/{d.day}({WEEKDAYS[d.weekday()]})"


def due_label(value: str | None, today: date) -> str:
    """짧은 표시: 2일 지남, 오늘, 내일, D-2, 미정."""
    if value is None:
        return "미정"
    days = (date.fromisoformat(value) - today).days
    if days < 0:
        return f"{-days}일 지남"
    return {0: "오늘", 1: "내일"}.get(days, f"D-{days}")


def when(value: str | None, time: str | None) -> str:
    """1/3(일) 16:30. 날짜가 없으면 미정."""
    if value is None:
        return "미정"
    return long_date(value) + (f" {time}" if time else "")


def names(assignees: list[tuple[str, str]]) -> str:
    """담당자 이름(학번은 뺀다)."""
    if not assignees:
        return "미확인"
    shown = ", ".join(safe(people.real_name(name), 20) for _, name in assignees[:MAX_NAMES])
    rest = len(assignees) - MAX_NAMES
    return shown + (f" 외 {rest}명" if rest > 0 else "")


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
