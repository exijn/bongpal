"""분석 컨텍스트와 프롬프트 구성.

대기 중인 메시지(일반 채널 + 스레드/포럼 포스트)를 오래된 순으로 묶음으로 나눈다.
묶음마다 미완료 업무, 가까운 일정, 구성원(메시지 작성자와 멘션, 미완료 업무 담당자),
현재 시각을 붙여 프롬프트 하나를 만든다. 프롬프트 전체 길이는 `max_chars`를 넘지 않는다.

메시지 본문은 지시문과 섞이지 않게 JSON으로 인코딩해 `<discord_messages>` 블록 안에만
넣는다. `<`, `>`, `&`는 유니코드 이스케이프로 바꿔 본문이 블록을 닫거나 새 태그를 열 수
없게 한다.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from bongpal import collector, tasks
from bongpal.ai.apply import BatchContext
from bongpal.timeutil import parse_iso

PROMPT_VERSION = "analyze_v2"
PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"

DEFAULT_MAX_CHARS = 60_000
MAX_MESSAGE_CHARS = 1_500
MAX_CONTEXT_TASKS = 80
MAX_CONTEXT_EVENTS = 40
EVENT_WINDOW_DAYS = 30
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
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _channel_names(conn: sqlite3.Connection) -> dict[str, str]:
    return {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM sources")}


def _message_entry(row: sqlite3.Row, names: dict[str, str], tz: ZoneInfo) -> dict:
    content = row["content"] or ""
    if len(content) > MAX_MESSAGE_CHARS:
        content = content[:MAX_MESSAGE_CHARS] + "…(생략)"
    sent = parse_iso(row["created_at"]).astimezone(tz)
    is_thread = row["source_id"] != row["top_channel_id"]
    return {
        "id": row["id"],
        "channel": names.get(row["top_channel_id"], ""),
        "thread": names.get(row["source_id"], "") if is_thread else None,
        "author_id": row["author_id"],
        "author": row["author_name"],
        # 상대 날짜("내일")를 이 메시지 기준으로 바꾸도록 요일까지 준다.
        "time": f"{sent.strftime('%Y-%m-%d')} ({WEEKDAYS[sent.weekday()]}) {sent:%H:%M}",
        "reply_to": row["reply_to_id"],
        "content": content,
    }


def _task_entry(t: tasks.Task) -> dict:
    return {
        "id": t.id,
        "title": t.title,
        "status": t.status,
        "due_date": t.due_date,
        "assignees": [{"id": uid, "name": name} for uid, name in t.assignees],
    }


def _event_entry(e: tasks.Event) -> dict:
    return {"id": e.id, "title": e.title, "date": e.start_date, "time": e.start_time}


def _now_text(now: datetime, tz: ZoneInfo) -> str:
    local = now.astimezone(tz)
    return f"{local.strftime('%Y-%m-%d %H:%M')} ({WEEKDAYS[local.weekday()]}요일, {tz.key})"


def _render(template: str, now_text: str, members: dict, task_list, event_list, messages) -> str:
    return (
        template.replace("{{NOW}}", now_text)
        .replace("{{MEMBERS}}", _safe_json(members))
        .replace("{{TASKS}}", _safe_json(task_list))
        .replace("{{EVENTS}}", _safe_json(event_list))
        .replace("{{MESSAGES}}", "\n".join(_safe_json(m) for m in messages))
    )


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

    open_tasks = tasks.list_tasks(conn)[:MAX_CONTEXT_TASKS]
    events = tasks.list_events(
        conn, today.isoformat(), (today + timedelta(days=EVENT_WINDOW_DAYS)).isoformat()
    )[:MAX_CONTEXT_EVENTS]
    task_list = [_task_entry(t) for t in open_tasks]
    event_list = [_event_entry(e) for e in events]
    task_members = {uid: name for t in open_tasks for uid, name in t.assignees}
    now_text = _now_text(now, tz)

    pending = collector.pending_messages(conn)
    batches: list[Batch] = []
    i = 0
    while i < len(pending) and (max_batches is None or len(batches) < max_batches):
        messages: list[dict] = []
        members = dict(task_members)
        prompt = ""
        while i < len(pending):
            row = pending[i]
            entry = _message_entry(row, names, tz)
            trial_members = dict(members)
            trial_members[row["author_id"]] = row["author_name"]
            for m in json.loads(row["mentions"]):
                trial_members[m["id"]] = m["name"]
            trial = _render(
                template, now_text, trial_members, task_list, event_list, [*messages, entry]
            )
            if len(trial) > max_chars:
                if not messages:
                    raise ValueError("메시지 하나도 넣을 수 없을 만큼 max_chars가 작습니다")
                break
            messages.append(entry)
            members = trial_members
            prompt = trial
            i += 1
        ids = [m["id"] for m in messages]
        batches.append(
            Batch(
                prompt=prompt,
                message_ids=ids,
                context=BatchContext(message_ids=set(ids), members=members, today=today),
            )
        )
    return batches
