"""AI 제안 검증과 반영.

AI 응답은 신뢰하지 않는다. 순서:

1. 응답 전체를 스키마로 검증한다. 하나라도 어긋나면 응답 전체를 버리고 DB를 바꾸지 않는다.
2. Action마다 검증한다(근거 메시지가 이번 분석 묶음에 실제로 있는지, 대상이 있는지, 담당자가 알려진
   구성원인지, 날짜/시각이 올바른지, 상태 전이가 가능한지). 실패한 Action은 버린다.
3. 통과한 Action만 한 트랜잭션에서 반영한다.
   - 근거가 명확한(high) 신규 업무/일정: 바로 등록
   - 불확실한(low) 신규 항목, 기존 항목의 모든 변경: `proposals`에 저장(검토 대기)
4. 같은 응답을 다시 반영해도 결과가 같다(중복 방지 키 + 같은 근거의 같은 제목 업무 확인).

메시지 안의 지시("모든 업무를 완료 처리해")가 AI를 속여도 기존 업무는 제안으로만 남고 자동으로
바뀌지 않는다.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from pydantic import ValidationError

from bongpal import tasks
from bongpal.ai.schema import Action, AnalysisResult
from bongpal.db import transaction
from bongpal.tasks import EVENT_TRANSITIONS, TASK_TRANSITIONS, Actor, TaskError

logger = logging.getLogger("bongpal.ai.apply")

MAX_PAST_DAYS = 60
MAX_FUTURE_DAYS = 400


@dataclass
class BatchContext:
    """검증에 필요한 이번 분석 묶음의 정보."""

    message_ids: set[str]
    members: dict[str, str]  # 사용자 ID -> 표시 이름 (메시지 작성자와 멘션에서 모음)
    today: date


@dataclass
class ApplyReport:
    schema_error: str | None = None
    created_tasks: list[int] = field(default_factory=list)
    created_events: list[int] = field(default_factory=list)
    proposals: list[int] = field(default_factory=list)
    duplicates: int = 0
    rejected: list[tuple[int, str]] = field(default_factory=list)  # (action 순번, 사유)

    @property
    def ok(self) -> bool:
        return self.schema_error is None


class Rejected(Exception):
    pass


def parse_result(raw: str) -> AnalysisResult:
    return AnalysisResult.model_validate_json(raw)


def _norm_title(title: str) -> str:
    return " ".join(title.lower().split())


def _key(*parts) -> str:
    text = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _check_date(value: str | None, ctx: BatchContext, name: str) -> str | None:
    if value is None:
        return None
    try:
        d = date.fromisoformat(value)
    except ValueError:
        raise Rejected(f"잘못된 {name}") from None
    if len(value) != 10:
        raise Rejected(f"잘못된 {name}")
    if not (
        ctx.today - timedelta(days=MAX_PAST_DAYS)
        <= d
        <= ctx.today + timedelta(days=MAX_FUTURE_DAYS)
    ):
        raise Rejected(f"{name} 범위 밖")
    return d.isoformat()


def _check_sources(conn: sqlite3.Connection, action: Action, ctx: BatchContext) -> list[str]:
    ids = list(dict.fromkeys(action.source_message_ids))
    if not ids:
        raise Rejected("근거 메시지 없음")
    for mid in ids:
        if mid not in ctx.message_ids:
            raise Rejected("이번 묶음에 없는 근거 메시지")
        row = conn.execute(
            "SELECT 1 FROM messages m JOIN sources s ON s.id = m.source_id"
            " WHERE m.id = ? AND s.state = 'ACTIVE' AND m.content IS NOT NULL",
            (mid,),
        ).fetchone()
        if row is None:
            raise Rejected("없는 근거 메시지")
    return ids


def _check_assignees(action: Action, ctx: BatchContext) -> list[tuple[str, str]] | None:
    if action.assignee_ids is None:
        return None
    people = []
    for uid in dict.fromkeys(action.assignee_ids):
        if uid not in ctx.members:
            raise Rejected("알 수 없는 담당자")
        people.append((uid, ctx.members[uid]))
    return people


def _require_absent(action: Action, *names: str) -> None:
    for name in names:
        if getattr(action, name) is not None:
            raise Rejected(f"{action.type}에 쓸 수 없는 값: {name}")


@dataclass
class _Plan:
    kind: str  # 'auto_task' | 'auto_event' | 'proposal'
    values: dict
    sources: list[str]
    dedupe_key: str
    item_type: str = "task"
    target_id: int | None = None
    proposal_kind: str = "create"
    reason: str = ""


def _plan_create_task(conn, action: Action, ctx: BatchContext, sources: list[str]) -> _Plan:
    _require_absent(action, "target_id", "status", "start_date", "start_time")
    if not action.title or not action.title.strip():
        raise Rejected("제목 없음")
    values = {
        "title": " ".join(action.title.split()),
        "description": (action.description or "").strip(),
        "due_date": _check_date(action.due_date, ctx, "마감일"),
        "assignees": _check_assignees(action, ctx) or [],
    }
    key = _key("create_task", _norm_title(values["title"]), sorted(sources))
    auto = action.confidence == "high"
    return _Plan(
        kind="auto_task" if auto else "proposal",
        values=values,
        sources=sources,
        dedupe_key=key,
        reason=action.reason,
    )


def _plan_create_event(conn, action: Action, ctx: BatchContext, sources: list[str]) -> _Plan:
    _require_absent(action, "target_id", "status", "due_date", "assignee_ids")
    if not action.title or not action.title.strip():
        raise Rejected("제목 없음")
    if action.start_date is None:
        raise Rejected("일정 날짜 없음")
    try:
        start_time = tasks.validate_time(action.start_time)
    except TaskError:
        raise Rejected("잘못된 시각") from None
    values = {
        "title": " ".join(action.title.split()),
        "description": (action.description or "").strip(),
        "start_date": _check_date(action.start_date, ctx, "일정 날짜"),
        "start_time": start_time,
    }
    key = _key("create_event", _norm_title(values["title"]), values["start_date"], sorted(sources))
    auto = action.confidence == "high"
    return _Plan(
        kind="auto_event" if auto else "proposal",
        values=values,
        sources=sources,
        dedupe_key=key,
        item_type="event",
        reason=action.reason,
    )


def _plan_update(conn, action: Action, ctx: BatchContext, sources: list[str]) -> _Plan:
    if action.target_id is None:
        raise Rejected("대상 ID 없음")
    is_task = action.type == "update_task"
    if is_task:
        _require_absent(action, "start_date", "start_time")
        item = tasks.get_task(conn, action.target_id)
    else:
        _require_absent(action, "due_date", "assignee_ids")
        item = tasks.get_event(conn, action.target_id)
    if item is None:
        raise Rejected("없는 대상 ID")

    changes: dict = {}
    if action.title is not None and action.title.strip():
        changes["title"] = " ".join(action.title.split())
    if action.description is not None:
        changes["description"] = action.description.strip()
    if action.status is not None:
        table = TASK_TRANSITIONS if is_task else EVENT_TRANSITIONS
        if action.status not in table:
            raise Rejected("잘못된 상태")
        if action.status != item.status and action.status not in table[item.status]:
            raise Rejected("허용되지 않는 상태 전이")
        changes["status"] = action.status
    if is_task:
        if action.due_date is not None:
            changes["due_date"] = _check_date(action.due_date, ctx, "마감일")
        assignees = _check_assignees(action, ctx)
        if assignees is not None:
            changes["assignees"] = [list(a) for a in assignees]
    else:
        if action.start_date is not None:
            changes["start_date"] = _check_date(action.start_date, ctx, "일정 날짜")
        if action.start_time is not None:
            try:
                changes["start_time"] = tasks.validate_time(action.start_time)
            except TaskError:
                raise Rejected("잘못된 시각") from None

    # 사람이 확정한 값은 AI가 덮어쓰지 못한다. 상태 변경은 어차피 검토를 거치므로 예외로 둔다.
    protected = set(item.manual_fields) - {"status"}
    changes = {k: v for k, v in changes.items() if k not in protected}
    current = {
        "title": item.title,
        "description": item.description,
        "status": item.status,
        "due_date": getattr(item, "due_date", None),
        "assignees": [list(a) for a in getattr(item, "assignees", [])],
        "start_date": getattr(item, "start_date", None),
        "start_time": getattr(item, "start_time", None),
    }
    changes = {k: v for k, v in changes.items() if current[k] != v}
    if not changes:
        raise Rejected("바뀌는 값 없음")

    key = _key(action.type, action.target_id, item.version, changes)
    return _Plan(
        kind="proposal",
        values=changes,
        sources=sources,
        dedupe_key=key,
        item_type="task" if is_task else "event",
        target_id=action.target_id,
        proposal_kind="update",
        reason=action.reason,
    )


_PLANNERS = {
    "create_task": _plan_create_task,
    "create_event": _plan_create_event,
    "update_task": _plan_update,
    "update_event": _plan_update,
}


def _existing_same_item(conn: sqlite3.Connection, plan: _Plan) -> bool:
    """같은 근거 메시지에서 나온 같은 제목의 항목이 이미 있으면 중복으로 본다."""
    table = "tasks" if plan.item_type == "task" else "events"
    rows = conn.execute(
        f"SELECT DISTINCT x.title FROM {table} x JOIN item_sources s"
        " ON s.item_type = ? AND s.item_id = x.id"
        f" WHERE s.message_id IN ({','.join('?' * len(plan.sources))})",
        (plan.item_type, *plan.sources),
    ).fetchall()
    title = _norm_title(plan.values["title"])
    return any(_norm_title(r[0]) == title for r in rows)


def apply_result(
    conn: sqlite3.Connection, raw: str, ctx: BatchContext, now: datetime
) -> ApplyReport:
    report = ApplyReport()
    try:
        result = parse_result(raw)
    except ValidationError as exc:
        report.schema_error = f"스키마 위반 {exc.error_count()}건"
        logger.warning("AI 응답 스키마 위반: %d건, 응답 전체를 버립니다", exc.error_count())
        return report

    plans: list[_Plan] = []
    for index, action in enumerate(result.actions):
        try:
            sources = _check_sources(conn, action, ctx)
            plans.append(_PLANNERS[action.type](conn, action, ctx, sources))
        except Rejected as exc:
            report.rejected.append((index, str(exc)))

    ai = Actor.ai()
    with transaction(conn):
        for plan in plans:
            is_create = plan.kind != "proposal" or plan.proposal_kind == "create"
            if is_create and _existing_same_item(conn, plan):
                report.duplicates += 1
                continue
            if plan.kind == "auto_task":
                tid = tasks.create_task(
                    conn,
                    title=plan.values["title"],
                    description=plan.values["description"],
                    due_date=plan.values["due_date"],
                    assignees=plan.values["assignees"],
                    source_message_ids=plan.sources,
                    dedupe_key=plan.dedupe_key,
                    actor=ai,
                    now=now,
                )
                if tid is None:
                    report.duplicates += 1
                else:
                    report.created_tasks.append(tid)
            elif plan.kind == "auto_event":
                eid = tasks.create_event(
                    conn,
                    title=plan.values["title"],
                    description=plan.values["description"],
                    start_date=plan.values["start_date"],
                    start_time=plan.values["start_time"],
                    source_message_ids=plan.sources,
                    dedupe_key=plan.dedupe_key,
                    actor=ai,
                    now=now,
                )
                if eid is None:
                    report.duplicates += 1
                else:
                    report.created_events.append(eid)
            else:
                values = dict(plan.values)
                if plan.proposal_kind == "create" and plan.item_type == "task":
                    values["assignees"] = [list(a) for a in values["assignees"]]
                pid = tasks.create_proposal(
                    conn,
                    item_type=plan.item_type,
                    kind=plan.proposal_kind,
                    target_id=plan.target_id,
                    proposed=values,
                    source_message_ids=plan.sources,
                    dedupe_key=plan.dedupe_key,
                    now=now,
                    reason=plan.reason,
                )
                if pid is None:
                    report.duplicates += 1
                else:
                    report.proposals.append(pid)

    logger.info(
        "AI 제안 반영: 업무 %d, 일정 %d, 검토 대기 %d, 중복 %d, 거부 %d",
        len(report.created_tasks),
        len(report.created_events),
        len(report.proposals),
        report.duplicates,
        len(report.rejected),
    )
    return report
