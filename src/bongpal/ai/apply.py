"""AI 제안 검증과 반영.

AI 응답은 신뢰하지 않는다. 순서:

1. 응답 전체를 스키마로 검증한다. 하나라도 어긋나면 응답 전체를 버리고 DB를 바꾸지 않는다.
2. Action마다 검증한다(근거 메시지가 이번 분석 묶음에 실제로 있는지, 대상이 있는지, 날짜와 시각이
   올바른지). 실패한 Action은 버린다. 담당자는 AI가 적은 근거(말한 사람, 부른 이름, 멘션)를
   앱이 실제 메시지와 구성원 목록에서 확인하고, 확인되지 않으면 비워 둔다.
3. 통과한 Action만 한 트랜잭션에서 반영한다.
   - 근거가 명확한(high) 새 일정: 바로 등록
   - 불확실한(low) 새 일정, 이미 있는 일정의 모든 변경: `proposals`에 저장(검토 대기)
4. 같은 응답을 다시 반영해도 결과가 같다. 사람이 "일정 아님"으로 뺀 것은 다시 만들지 않는다.

메시지 안의 지시("모든 일정을 완료 처리해")가 AI를 속여도 이미 있는 일정은 제안으로만 남고 자동으로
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

from bongpal import items, people
from bongpal.ai.schema import Action, AnalysisResult
from bongpal.db import transaction
from bongpal.items import Actor, ItemError

logger = logging.getLogger("bongpal.ai.apply")

MAX_PAST_DAYS = 60
MAX_FUTURE_DAYS = 400


@dataclass
class BatchContext:
    """검증에 필요한 이번 분석 묶음의 정보."""

    message_ids: set[str]
    today: date


@dataclass
class ApplyReport:
    schema_error: str | None = None
    created: list[int] = field(default_factory=list)
    proposals: list[int] = field(default_factory=list)
    duplicates: int = 0
    rejected: list[tuple[int, str]] = field(default_factory=list)  # (action 순번, 사유)

    @property
    def ok(self) -> bool:
        return self.schema_error is None


class Rejected(Exception):
    pass


def _key(*parts) -> str:
    text = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _check_date(value: str | None, ctx: BatchContext) -> str | None:
    if value is None:
        return None
    try:
        d = date.fromisoformat(value)
    except ValueError:
        raise Rejected("잘못된 날짜") from None
    if len(value) != 10:
        raise Rejected("잘못된 날짜")
    first, last = timedelta(days=MAX_PAST_DAYS), timedelta(days=MAX_FUTURE_DAYS)
    if not (ctx.today - first <= d <= ctx.today + last):
        raise Rejected("날짜 범위 밖")
    return d.isoformat()


def _check_time(value: str | None) -> str | None:
    try:
        return items.validate_time(value)
    except ItemError:
        raise Rejected("잘못된 시각") from None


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


def resolve_assignees(
    conn: sqlite3.Connection, action: Action, message_ids: set[str]
) -> list[tuple[str, str]]:
    """AI가 적은 근거로 담당자를 정한다. 확인되지 않는 사람은 뺀다(미확인)."""
    members = people.members(conn)
    found: dict[str, str] = {}
    for p in action.assignees or []:
        if p.message_id not in message_ids:
            continue
        row = conn.execute(
            "SELECT author_id, content FROM messages WHERE id = ? AND content IS NOT NULL",
            (p.message_id,),
        ).fetchone()
        if row is None:
            continue
        uid = None
        if p.how == "speaker":
            uid = row["author_id"]
        elif p.how == "mentioned":
            number = (p.name or "").strip("<@!>")
            if f"<@{number}>" in row["content"] or f"<@!{number}>" in row["content"]:
                uid = number
        elif people.is_called_in(row["content"], p.name or ""):
            uid = people.match_name(members, p.name or "")
        if uid in members:
            found[uid] = members[uid]
    return list(found.items())


@dataclass
class _Plan:
    values: dict
    sources: list[str]
    dedupe_key: str
    reason: str
    auto: bool = False
    target_id: int | None = None


def _plan_create(conn, action: Action, ctx: BatchContext, sources: list[str]) -> _Plan:
    if action.target_id is not None or action.status is not None:
        raise Rejected("create_item에 쓸 수 없는 값")
    title = " ".join((action.title or "").split())
    if not title:
        raise Rejected("제목 없음")
    when = _check_date(action.date, ctx)
    values = {
        "title": title,
        "date": when,
        "time": _check_time(action.time) if when else None,
        "assignees": resolve_assignees(conn, action, ctx.message_ids),
    }
    key = _key("create_item", title.lower(), when, sorted(sources))
    return _Plan(values, sources, key, action.reason, auto=action.confidence == "high")


def _plan_update(conn, action: Action, ctx: BatchContext, sources: list[str]) -> _Plan:
    item = items.get(conn, action.target_id) if action.target_id is not None else None
    if item is None or item.hidden:
        raise Rejected("없는 대상 ID")
    changes: dict = {}
    if action.title and action.title.strip():
        changes["title"] = " ".join(action.title.split())
    if action.date is not None:
        changes["date"] = _check_date(action.date, ctx)
    if action.time is not None:
        changes["time"] = _check_time(action.time)
    if action.assignees:
        # 확인되지 않은 담당자로 있는 담당자를 지우지 않는다.
        if assignees := resolve_assignees(conn, action, ctx.message_ids):
            changes["assignees"] = assignees
    if action.status == "CANCELLED":
        changes["hidden"] = items.CANCELLED
    elif action.status is not None:
        changes["status"] = action.status

    # 사람이 고친 값은 바꾸자고도 하지 않는다. 상태는 진행에 따라 바뀌므로 제안까지는 한다.
    protected = set(item.manual_fields) - {"status"}
    changes = {k: v for k, v in changes.items() if k not in protected}
    if {a[0] for a in changes.get("assignees", [])} == {a[0] for a in item.assignees}:
        changes.pop("assignees", None)
    changes = {k: v for k, v in changes.items() if getattr(item, k) != v}
    if not changes:
        raise Rejected("바뀌는 값 없음")
    # 같은 일정을 같은 값으로 바꾸자는 제안은 일정이 그대로인 동안 한 번만 만든다.
    key = _key("update_item", item.id, items.last_log_id(conn, item.id), changes)
    return _Plan(changes, sources, key, action.reason, target_id=item.id)


def apply_result(
    conn: sqlite3.Connection, raw: str, ctx: BatchContext, now: datetime
) -> ApplyReport:
    report = ApplyReport()
    try:
        result = AnalysisResult.model_validate_json(raw)
    except ValidationError as exc:
        report.schema_error = f"스키마 위반 {exc.error_count()}건"
        logger.warning("AI 응답 스키마 위반: %d건, 응답 전체를 버립니다", exc.error_count())
        return report

    with transaction(conn):
        plans: list[_Plan] = []
        for index, action in enumerate(result.actions):
            plan = _plan_create if action.type == "create_item" else _plan_update
            try:
                sources = _check_sources(conn, action, ctx)
                plans.append(plan(conn, action, ctx, sources))
            except Rejected as exc:
                report.rejected.append((index, str(exc)))

        for p in plans:
            if p.target_id is None and items.already_known(conn, p.values["title"], p.sources):
                report.duplicates += 1
                continue
            if p.auto:
                new = items.create(
                    conn,
                    **p.values,
                    source_message_ids=p.sources,
                    dedupe_key=p.dedupe_key,
                    actor=Actor.ai(),
                    now=now,
                )
                done = report.created
            else:
                new = items.create_proposal(
                    conn,
                    kind="create" if p.target_id is None else "update",
                    target_id=p.target_id,
                    proposed=p.values,
                    source_message_ids=p.sources,
                    dedupe_key=p.dedupe_key,
                    now=now,
                    reason=p.reason,
                )
                done = report.proposals
            if new is None:
                report.duplicates += 1
            else:
                done.append(new)

    logger.info(
        "AI 제안 반영: 일정 %d, 검토 대기 %d, 중복 %d, 거부 %d",
        len(report.created),
        len(report.proposals),
        report.duplicates,
        len(report.rejected),
    )
    return report


def apply_fill(conn: sqlite3.Connection, raw: str, item_ids: list[int], now: datetime) -> list[int]:
    """비어 있는 담당자 채우기 결과를 반영한다. 그 일정의 원본 메시지에 있는 근거만 인정한다."""
    try:
        result = AnalysisResult.model_validate_json(raw)
    except ValidationError as exc:
        logger.warning("담당자 채우기 응답 스키마 위반: %d건", exc.error_count())
        return []
    filled = []
    with transaction(conn):
        for action in result.actions:
            if action.type != "update_item" or action.target_id not in item_ids:
                continue
            item = items.get(conn, action.target_id)
            if item is None:
                continue
            assignees = resolve_assignees(conn, action, set(item.source_message_ids))
            if items.fill_assignees(conn, item.id, assignees, now):
                filled.append(item.id)
    return filled
