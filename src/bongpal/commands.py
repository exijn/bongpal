"""슬래시 명령과 검토 버튼의 처리 로직.

Discord 객체에 의존하지 않는 순수 함수만 둔다. `bot.py`가 상호작용에서 사용자 ID와 역할 ID를 꺼내
`actor_for`로 권한을 정하고 여기 함수를 부른다. 모든 응답은 본인에게만 보인다(ephemeral).

- 지정 서버의 학생회 역할(또는 관리자 역할)만 명령을 쓸 수 있다.
- `/review`, `/status`, `/channel *`은 관리자만.
- 업무 수정/완료는 담당자와 관리자만(`tasks.can_modify_task`).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from bongpal import collector, render, tasks
from bongpal.guild import ResolutionResult
from bongpal.tasks import Actor, PermissionDenied, TaskError

ADMIN_ONLY = frozenset({"review", "status", "channel"})
REVIEW_PAGE_SIZE = 5
REVIEW_PREFIX = "bongpal:review"


@dataclass
class Reply:
    text: str
    # 검토 버튼: (제안 ID, 버튼에 쓸 짧은 설명)
    review_items: list[tuple[int, str]] | None = None


def actor_for(
    user_id: str, role_ids: set[str], resolution: ResolutionResult | None, guild_id: str | None
) -> Actor | None:
    """지정 서버의 학생회/관리자면 Actor, 아니면 None."""
    if resolution is None or guild_id != resolution.guild_id or resolution.member_role_id is None:
        return None
    is_admin = bool(role_ids & set(resolution.admin_role_ids))
    is_member = resolution.member_role_id == resolution.guild_id or (
        resolution.member_role_id in role_ids
    )
    if not (is_member or is_admin):
        return None
    return Actor("user", user_id, is_admin=is_admin, is_member=True)


def check_access(actor: Actor | None, command: str) -> None:
    if actor is None:
        raise PermissionDenied("학생회 구성원만 쓸 수 있어요")
    if command in ADMIN_ONLY and not actor.is_admin:
        raise PermissionDenied("관리자만 쓸 수 있어요")


def _today(now: datetime, tz: str) -> date:
    return now.astimezone(ZoneInfo(tz)).date()


def _list_reply(conn, guild_id: str, title: str, items: list[tasks.Task], today: date) -> Reply:
    if not items:
        return Reply(f"**{title}**\n없어요.")
    lines = [f"**{title}** ({len(items)}건)"]
    lines += [render.task_line(conn, guild_id, t, today) for t in items]
    return Reply(render.fit_lines(lines))


# --- 조회 ---------------------------------------------------------------------------


def todo(conn: sqlite3.Connection, guild_id: str, now: datetime, tz: str) -> Reply:
    return _list_reply(conn, guild_id, "미완료 업무", tasks.list_tasks(conn), _today(now, tz))


def mytodo(conn, guild_id: str, actor: Actor, now: datetime, tz: str) -> Reply:
    mine = tasks.list_tasks(conn, assignee_id=actor.id)
    return _list_reply(conn, guild_id, "내 업무", mine, _today(now, tz))


def today_view(conn: sqlite3.Connection, guild_id: str, now: datetime, tz: str) -> Reply:
    today = _today(now, tz)
    events = tasks.list_events(conn, today.isoformat(), today.isoformat())
    open_tasks = tasks.list_tasks(conn)
    due_today = [t for t in open_tasks if t.due_date == today.isoformat()]
    overdue = [t for t in open_tasks if t.due_date and t.due_date < today.isoformat()]
    lines = [f"**오늘 ({today.month}/{today.day})**", "", "**일정**"]
    lines += [render.event_line(conn, guild_id, e) for e in events] or ["없어요."]
    lines += ["", "**오늘 마감**"]
    lines += [render.task_line(conn, guild_id, t, today) for t in due_today] or ["없어요."]
    if overdue:
        lines += ["", "**기한 지남**"]
        lines += [render.task_line(conn, guild_id, t, today) for t in overdue]
    return Reply(render.fit_lines(lines))


# --- 업무 변경 ------------------------------------------------------------------------


def task_create(
    conn,
    actor: Actor,
    now: datetime,
    *,
    title: str,
    due_date: str | None = None,
    assignee: tuple[str, str] | None = None,
    description: str = "",
) -> Reply:
    tid = tasks.create_task(
        conn,
        title=title,
        description=description,
        due_date=due_date,
        assignees=[assignee] if assignee else [],
        actor=actor,
        now=now,
    )
    return Reply(f"업무 `#{tid}`을(를) 등록했어요.")


def task_edit(
    conn,
    actor: Actor,
    now: datetime,
    task_id: int,
    *,
    title: str | None = None,
    due_date: str | None = None,
    clear_due: bool = False,
    status: str | None = None,
    assignee: tuple[str, str] | None = None,
    clear_assignee: bool = False,
) -> Reply:
    changes: dict = {}
    if title is not None:
        changes["title"] = title
    if clear_due:
        changes["due_date"] = None
    elif due_date is not None:
        changes["due_date"] = due_date
    if status is not None:
        changes["status"] = status
    if clear_assignee:
        changes["assignees"] = []
    elif assignee is not None:
        changes["assignees"] = [assignee]
    if not changes:
        return Reply("바꿀 내용을 하나 이상 입력해 주세요.")
    task = tasks.update_task(conn, task_id, changes, actor=actor, now=now)
    return Reply(f"업무 `#{task.id}`을(를) 고쳤어요. (버전 {task.version})")


def task_done(conn, actor: Actor, now: datetime, task_id: int) -> Reply:
    tasks.update_task(conn, task_id, {"status": "COMPLETED"}, actor=actor, now=now)
    return Reply(f"업무 `#{task_id}`을(를) 완료했어요.")


# --- 검토 ---------------------------------------------------------------------------


def _describe_proposal(conn, p: tasks.Proposal) -> str:
    v = p.proposed
    kind = "업무" if p.item_type == "task" else "일정"
    if p.kind == "create":
        head = f"새 {kind}: {render.safe(v.get('title', ''))}"
        extra = []
        if v.get("due_date"):
            extra.append(f"마감 {v['due_date']}")
        if v.get("start_date"):
            extra.append(f"{v['start_date']} {v.get('start_time') or ''}".strip())
        if v.get("assignees"):
            extra.append("담당 " + ", ".join(render.safe(a[1], 30) for a in v["assignees"]))
        return head + (" · " + " · ".join(extra) if extra else "")
    target = (
        tasks.get_task(conn, p.target_id, include_hidden=True)
        if p.item_type == "task"
        else tasks.get_event(conn, p.target_id, include_hidden=True)
    )
    name = render.safe(target.title) if target else "(없어짐)"
    changes = []
    for key, value in v.items():
        if key == "status":
            changes.append(f"상태 → {render.STATUS_LABELS.get(value, value)}")
        elif key == "assignees":
            changes.append("담당 → " + (", ".join(render.safe(a[1], 30) for a in value) or "없음"))
        else:
            label = {
                "title": "제목",
                "description": "설명",
                "due_date": "마감",
                "start_date": "날짜",
                "start_time": "시각",
            }.get(key, key)
            changes.append(f"{label} → {render.safe(str(value), 60)}")
    return f"{kind} `#{p.target_id}` {name}: " + ", ".join(changes)


def review_list(conn: sqlite3.Connection, guild_id: str) -> Reply:
    """DB를 그때그때 조회한다. 재시작 후에도 대기 중인 제안이 그대로 보인다."""
    pending = tasks.pending_proposals(conn)
    if not pending:
        return Reply("검토할 제안이 없어요.", review_items=[])
    page = pending[:REVIEW_PAGE_SIZE]
    lines = [
        f"**검토 대기 {len(pending)}건**"
        + (f" (앞의 {len(page)}건)" if len(pending) > len(page) else "")
    ]
    items = []
    for p in page:
        desc = _describe_proposal(conn, p)
        links = [render.message_link(conn, guild_id, m) for m in p.source_message_ids]
        link = next((x for x in links if x), None)
        lines.append(f"`제안 #{p.id}` {desc}" + (f" · [근거](<{link}>)" if link else ""))
        if p.reason:
            lines.append(f"  └ {render.safe(p.reason, 150)}")
        items.append((p.id, f"#{p.id}"))
    return Reply(render.fit_lines(lines), review_items=items)


def review_button_id(action: str, proposal_id: int) -> str:
    return f"{REVIEW_PREFIX}:{action}:{proposal_id}"


def parse_review_button(custom_id: str) -> tuple[str, int] | None:
    parts = custom_id.split(":")
    if (
        len(parts) != 4
        or ":".join(parts[:2]) != REVIEW_PREFIX
        or parts[2]
        not in (
            "approve",
            "reject",
        )
    ):
        return None
    try:
        return parts[2], int(parts[3])
    except ValueError:
        return None


def review_decide(conn, actor: Actor, now: datetime, action: str, proposal_id: int) -> Reply:
    check_access(actor, "review")
    _, message = tasks.decide_proposal(
        conn, proposal_id, approve=action == "approve", actor=actor, now=now
    )
    return Reply(f"제안 `#{proposal_id}`: {message}")


# --- 상태 ---------------------------------------------------------------------------


def status_view(conn: sqlite3.Connection, resolution: ResolutionResult | None, now, tz) -> Reply:
    lines = ["**박봉팔 상태**"]
    if resolution is None:
        lines.append("Discord 설정을 아직 해석하지 못했어요.")
    elif resolution.problems:
        lines.append("설정 문제: " + "; ".join(render.safe(p, 150) for p in resolution.problems))
    else:
        lines.append(
            f"수집 채널 {len(resolution.collected_channel_ids)}개, 제외 {len(resolution.skipped)}개"
        )
    day = _today(now, tz).isoformat()
    lines.append(
        f"오늘 AI 호출 {collector.ai_calls_on(conn, day)}회, 검토 대기 "
        f"{tasks.pending_proposal_count(conn)}건"
    )
    pending = len(collector.pending_messages(conn))
    if pending:
        lines.append(f"분석을 기다리는 메시지 {pending}개")

    rows = conn.execute(
        "SELECT run_key, stage, status, started_at, error, excluded_channels FROM run_log"
        " ORDER BY id DESC LIMIT 12"
    ).fetchall()
    lines += ["", "**최근 실행**"]
    if not rows:
        lines.append("아직 실행 기록이 없어요.")
    names = {c.id: c.name for c in resolution.channels} if resolution else {}
    for r in rows:
        line = f"{r['started_at'][:16].replace('T', ' ')} {r['run_key']} {r['stage']} {r['status']}"
        if r["error"]:
            line += f" — {render.safe(r['error'], 80)}"
        excluded = json.loads(r["excluded_channels"])
        if excluded:
            line += " · 이번에 제외: " + ", ".join(
                f"{render.safe(names.get(cid, cid), 30)}({reason})" for cid, reason in excluded
            )
        lines.append(line)
    return Reply(render.fit_lines(lines))


# --- 채널 관리 ------------------------------------------------------------------------


def _find_channel(resolution: ResolutionResult, name: str):
    needle = name.strip().lower()
    candidates = [
        c
        for c in resolution.channels
        if c.type in ("text", "announcement", "forum", "category") and needle in c.name.lower()
    ]
    exact = [c for c in candidates if c.name.lower() == needle]
    return exact if len(exact) == 1 else candidates


def channel_exclude(
    conn, actor: Actor, now: datetime, resolution: ResolutionResult | None, name: str
) -> tuple[Reply, bool]:
    """제외 목록에 넣고 즉시 수집을 멈추고 본문을 지운다. (응답, 해석을 다시 해야 하는지)"""
    check_access(actor, "channel")
    if resolution is None:
        raise TaskError("Discord 설정을 아직 해석하지 못했어요")
    matches = _find_channel(resolution, name)
    if len(matches) != 1:
        if not matches:
            return Reply(f"'{render.safe(name, 50)}'와 맞는 채널이 없어요."), False
        names = ", ".join(render.safe(c.name, 30) for c in matches[:10])
        return Reply(f"여러 채널이 맞아요: {names}. 더 정확한 이름을 써 주세요."), False
    target = matches[0]
    collector.add_exclusion(conn, target, actor.id, now)
    tops = {target.id} | {c.id for c in resolution.channels if c.parent_id == target.id}
    for top_id in tops:
        collector.exclude_now(conn, top_id, "COMMAND", now)
    kind = "카테고리" if target.type == "category" else "채널"
    return Reply(
        f"{kind} '{render.safe(target.name, 50)}'을(를) 제외했어요. 수집을 멈추고 "
        "저장된 본문을 지웠어요."
    ), True


def channel_include(conn, actor: Actor, name: str) -> tuple[Reply, bool]:
    check_access(actor, "channel")
    needle = name.strip().lower()
    rows = [r for r in collector.list_exclusions(conn) if needle in r["name"].lower()]
    exact = [r for r in rows if r["name"].lower() == needle]
    rows = exact if len(exact) == 1 else rows
    if len(rows) != 1:
        if not rows:
            return Reply("제외 목록에 그런 이름이 없어요."), False
        return Reply(
            "여러 항목이 맞아요: " + ", ".join(render.safe(r["name"], 30) for r in rows)
        ), False
    collector.remove_exclusion(conn, rows[0]["target_id"])
    return Reply(
        f"'{render.safe(rows[0]['name'], 50)}'을(를) 제외 목록에서 뺐어요. 공개 범위 검사를 "
        "통과하면 다음 수집부터 다시 모아요."
    ), True


REASON_LABELS = {
    "ENV_SEED": "초기 설정",
    "COMMAND": "명령어",
    "EXCLUDED": "제외 목록",
    "VISIBILITY": "공개 범위",
    "MEMBER_OVERWRITE": "개인별 권한 예외",
}


def channel_list(conn, actor: Actor, resolution: ResolutionResult | None) -> Reply:
    check_access(actor, "channel")
    lines = ["**제외 목록**"]
    rows = collector.list_exclusions(conn)
    if not rows:
        lines.append("없어요.")
    for r in rows:
        kind = "카테고리" if r["target_kind"] == "category" else "채널"
        lines.append(
            f"{kind} {render.safe(r['name'], 40)} · {REASON_LABELS.get(r['reason'], r['reason'])}"
            f" · {r['created_at'][:10]}"
        )
    if resolution is not None:
        auto = [(cid, reason) for cid, reason in resolution.skipped if reason != "EXCLUDED"]
        lines += ["", "**자동으로 제외된 채널**"]
        names = {c.id: c.name for c in resolution.channels}
        lines += [
            f"{render.safe(names.get(cid, cid), 40)} · {REASON_LABELS.get(reason, reason)}"
            for cid, reason in auto
        ] or ["없어요."]
    return Reply(render.fit_lines(lines))


def default_due_window(today: date) -> tuple[str, str]:
    return today.isoformat(), (today + timedelta(days=3)).isoformat()
