"""분석 컨텍스트와 프롬프트 구성.

대기 중인 메시지(일반 채널 + 스레드/포럼 포스트)를 오래된 순으로 묶음으로 나눈다.
묶음마다 열린 일정, 사람이 "일정 아님"으로 뺀 것, 구성원 이름, 현재 시각을 붙여 프롬프트 하나를
만든다. 프롬프트 전체 길이는 `max_chars`를 넘지 않는다.

메시지 본문은 지시문과 섞이지 않게 JSON으로 인코딩해 `<discord_messages>` 블록 안에만
넣는다. `<`, `>`, `&`는 유니코드 이스케이프로 바꿔 본문이 블록을 닫거나 새 태그를 열 수
없게 한다.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from bongpal import collector, items, people
from bongpal.ai.apply import BatchContext
from bongpal.timeutil import parse_iso

PROMPT_VERSION = "analyze_v3"
FILL_VERSION = "fill_v1"
PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"

DEFAULT_MAX_CHARS = 60_000
MAX_MESSAGE_CHARS = 1_500
MAX_CONTEXT_ITEMS = 120
MAX_NOT_ITEMS = 50
WEEKDAYS = "월화수목금토일"


@dataclass
class Batch:
    prompt: str
    message_ids: list[str]
    context: BatchContext


def load_template(version: str = PROMPT_VERSION) -> str:
    return (PROMPTS_DIR / f"{version}.md").read_text(encoding="utf-8")


def _safe_json(value) -> str:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    text = text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return text.replace("{{", "{\\u007b")  # 글 안의 "{{MESSAGES}}"가 자리 표시로 읽히지 않게


def _channel_names(conn: sqlite3.Connection) -> dict[str, str]:
    return {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM sources")}


def _message_entry(
    row: sqlite3.Row, names: dict[str, str], members: dict[str, str], tz: ZoneInfo
) -> dict:
    content = row["content"] or ""
    if len(content) > MAX_MESSAGE_CHARS:
        content = content[:MAX_MESSAGE_CHARS] + "…(생략)"
    sent = parse_iso(row["created_at"]).astimezone(tz)
    is_thread = row["source_id"] != row["top_channel_id"]
    return {
        "id": row["id"],
        "channel": names.get(row["top_channel_id"], ""),
        "thread": names.get(row["source_id"], "") if is_thread else None,
        "author": people.real_name(members.get(row["author_id"]) or row["author_name"]),
        # 상대 날짜("내일")를 이 메시지 기준으로 바꾸도록 요일까지 준다.
        "time": f"{sent.strftime('%Y-%m-%d')} ({WEEKDAYS[sent.weekday()]}) {sent:%H:%M}",
        "reply_to": row["reply_to_id"],
        "content": content,
    }


def _item_entry(i: items.Item) -> dict:
    return {
        "id": i.id,
        "title": i.title,
        "status": i.status,
        "date": i.date,
        "time": i.time,
        "assignees": [people.real_name(name) for _, name in i.assignees],
    }


def _now_text(now: datetime, tz: ZoneInfo) -> str:
    local = now.astimezone(tz)
    return f"{local.strftime('%Y-%m-%d %H:%M')} ({WEEKDAYS[local.weekday()]}요일, {tz.key})"


def _render(template: str, parts: dict[str, str]) -> str:
    for key, value in parts.items():
        template = template.replace("{{" + key + "}}", value)
    return template


def _member_names(members: dict[str, str]) -> str:
    return _safe_json(sorted({people.real_name(name) for name in members.values()}))


def build_batches(
    conn: sqlite3.Connection,
    now: datetime,
    tz_name: str,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    max_batches: int | None = None,
    template: str | None = None,
) -> list[Batch]:
    """대기 메시지를 오래된 순으로 묶는다. `max_batches`개까지만 만든다(남은 것은 다음 실행)."""
    tz = ZoneInfo(tz_name)
    template = template if template is not None else load_template()
    today = now.astimezone(tz).date()
    names = _channel_names(conn)

    members = people.members(conn)
    not_items = items.list_items(conn, items.STATUSES, hidden=items.NOT_ITEM)
    not_items.sort(key=lambda i: i.id, reverse=True)
    base = _render(
        template,
        {
            "NOW": _now_text(now, tz),
            "MEMBERS": _member_names(members),
            "ITEMS": _safe_json(
                [_item_entry(i) for i in items.list_items(conn)[:MAX_CONTEXT_ITEMS]]
            ),
            "NOT_ITEMS": _safe_json([i.title for i in not_items[:MAX_NOT_ITEMS]]),
        },
    )
    room = max_chars - len(base) + len("{{MESSAGES}}")

    batches: list[Batch] = []
    lines: list[str] = []
    ids: list[str] = []
    used = 0

    def flush() -> None:
        prompt = _render(base, {"MESSAGES": "\n".join(lines)})
        batches.append(Batch(prompt, list(ids), BatchContext(set(ids), today)))

    for row in collector.pending_messages(conn):
        line = _safe_json(_message_entry(row, names, members, tz))
        if len(line) > room:
            raise ValueError("메시지 하나도 넣을 수 없을 만큼 max_chars가 작습니다")
        if lines and used + 1 + len(line) > room:
            flush()
            lines, ids, used = [], [], 0
            if max_batches is not None and len(batches) >= max_batches:
                return batches
        used += len(line) + (1 if lines else 0)
        lines.append(line)
        ids.append(row["id"])
    if lines and (max_batches is None or len(batches) < max_batches):
        flush()
    return batches


def build_fill_prompt(
    conn: sqlite3.Connection,
    item_ids: list[int],
    tz_name: str,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> tuple[str, list[int]] | None:
    """담당자가 비어 있는 일정과 그 원본 메시지. 한 번에 못 넣은 일정은 다음 호출로 넘긴다."""
    tz = ZoneInfo(tz_name)
    names, members = _channel_names(conn), people.members(conn)
    base = _render(load_template(FILL_VERSION), {"MEMBERS": _member_names(members)})
    used, lines, included = len(base), [], []
    for item_id in item_ids:
        item = items.get(conn, item_id)
        if item is None or not item.is_open or item.assignees:
            continue
        marks = ",".join("?" * len(item.source_message_ids)) or "''"
        rows = conn.execute(
            f"SELECT * FROM messages WHERE id IN ({marks}) AND content IS NOT NULL"
            " ORDER BY CAST(id AS INTEGER)",
            item.source_message_ids,
        ).fetchall()
        if not rows:
            continue
        entry = {
            "item_id": item.id,
            "title": item.title,
            "messages": [_message_entry(r, names, members, tz) for r in rows],
        }
        line = _safe_json(entry)
        if included and used + len(line) + 1 > max_chars:
            break
        used += len(line) + 1
        lines.append(line)
        included.append(item.id)
    if not included:
        return None
    return _render(base, {"MESSAGES": "\n".join(lines)}), included
