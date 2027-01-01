"""embed 화면과 버튼, 선택 메뉴, 입력 창 처리.

Discord 연결에 의존하지 않는다. 화면 함수는 `Reply`를 돌려주고, `handle`은 눌린 것의 custom_id와
값을 받아 다음 화면을 돌려준다. 상태는 custom_id와 DB에만 있어서 재시작 뒤나 예전 브리핑에서도
동작하며, 누를 때마다 DB를 새로 읽고 권한을 다시 확인한다.

custom_id 모양은 `bongpal:<종류>:<값>...`이다.
- 두 번 눌러도 한 번만 바뀐다: 바꾸는 버튼에는 업무 `version`이 들어 있고, 다르면 바꾸지 않고 최신
  화면을 보여 준다. 이미 원하는 상태면 조용히 그 화면을 보여 준다.
- 검토는 결과 화면에 [다음]만 둔다. 승인을 빠르게 두 번 눌렀을 때 다음 제안까지 승인되지 않게 한다.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import discord

from bongpal import briefing, collector, render, tasks, ui
from bongpal.commands import REASON_LABELS, check_access
from bongpal.guild import ResolutionResult
from bongpal.tasks import Actor, TaskError
from bongpal.timeutil import parse_iso
from bongpal.ui import Button, Input, Modal, Option, Reply, Select

PREFIX = "bongpal"
PAGE_SIZE = 10
LIST_VIEWS = {"my": "내 업무", "all": "전체 업무", "today": "오늘"}
EMBED_LIST_BUDGET = 3800  # embed 하나만 쓰는 목록 화면(설명 제한 4096자)
DUE_HELP = "1/15, 내일, 2027-01-15"
STATUS_BUTTONS = [
    ("IN_PROGRESS", "진행 중", "primary"),
    ("COMPLETED", "완료", "success"),
    ("BLOCKED", "막힘", "danger"),
]


@dataclass
class Ctx:
    conn: sqlite3.Connection
    guild_id: str
    actor: Actor
    now: datetime
    tz: str

    @property
    def today(self) -> date:
        return self.now.astimezone(ZoneInfo(self.tz)).date()


def cid(*parts) -> str:
    return ":".join([PREFIX, *(str(p) for p in parts)])


def parse_due(text: str, today: date) -> str | None:
    """사람이 쓴 마감일. 빈 값은 None. 연도 없는 날짜는 오늘이나 그 뒤로 가장 가까운 날이다."""
    text = text.strip()
    if not text:
        return None
    words = {"오늘": 0, "내일": 1, "모레": 2}
    if text in words:
        return (today + timedelta(days=words[text])).isoformat()
    try:
        if m := re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", text, re.ASCII):
            return date(*(int(g) for g in m.groups())).isoformat()
        if m := re.fullmatch(r"(\d{1,2})/(\d{1,2})", text, re.ASCII):
            month, day = (int(g) for g in m.groups())
            this_year = date(today.year, month, day)
            if this_year >= today:
                return this_year.isoformat()
            return date(today.year + 1, month, day).isoformat()
    except ValueError:
        raise TaskError(f"달력에 없는 날짜예요: {render.safe(text, 30)}") from None
    raise TaskError(f"마감일을 알아볼 수 없어요: {render.safe(text, 30)} (예: {DUE_HELP})")


def _embed(title: str, color: int, body: str, footer: str | None = None) -> discord.Embed:
    embed = discord.Embed(title=title, color=color, description=body)
    if footer:
        embed.set_footer(text=footer)
    return embed


# --- 업무 목록 ------------------------------------------------------------------------


def _options(items: list[tasks.Task], today: date) -> list[Option]:
    """선택 메뉴 항목. 마크다운이 적용되지 않는 자리라 글을 그대로 쓴다."""
    out = []
    for t in items[: ui.MAX_OPTIONS]:
        who = ", ".join(name for _, name in t.assignees) or "담당자 없음"
        about = f"{render.due_label(t.due_date, today)} · {who}"
        out.append(Option(render.plain(t.title, 90), str(t.id), render.plain(about, 90)))
    return out


def _paged(items: list, page: int, per_page: int) -> tuple[list, int, int]:
    pages = max(1, -(-len(items) // per_page))
    page = min(max(page, 0), pages - 1)  # 그사이 줄었으면 마지막 쪽을 보여 준다
    return items[page * per_page : (page + 1) * per_page], page, pages


def _page_buttons(prefix: tuple, page: int, pages: int) -> list[list[Button]]:
    if pages < 2:
        return []
    return [
        [
            Button("이전", cid(*prefix, page - 1), disabled=page == 0),
            Button("다음", cid(*prefix, page + 1), disabled=page == pages - 1),
        ]
    ]


def _open_select(items: list[tasks.Task], view: str, page: int, today: date) -> list[Select]:
    if not items:
        return []
    return [Select(cid("open", view, page), "업무를 골라 자세히 보기", _options(items, today))]


def task_list(c: Ctx, view: str, page: int = 0) -> Reply:
    if view == "today":
        return today_view(c)
    items = tasks.list_tasks(c.conn, assignee_id=c.actor.id if view == "my" else None)
    title = LIST_VIEWS[view]
    if not items:
        text = "맡은 업무가 없어요." if view == "my" else "남은 업무가 없어요."
        return Reply(embeds=[_embed(title, ui.GREEN, text)], edit=True)
    shown, page, pages = _paged(items, page, PAGE_SIZE)
    lines = [render.task_item(c.conn, c.guild_id, t, c.today, show_status=True) for t in shown]
    body = render.fit_items(lines, max_items=PAGE_SIZE, budget=EMBED_LIST_BUDGET)
    footer = f"{page + 1}/{pages}쪽" if pages > 1 else None
    return Reply(
        embeds=[_embed(f"{title} {len(items)}건", ui.BLUE, body, footer)],
        rows=[
            *_open_select(shown, view, page, c.today),
            *_page_buttons(("list", view), page, pages),
        ],
        edit=True,
    )


def today_view(c: Ctx) -> Reply:
    t = c.today.isoformat()
    due = [x for x in tasks.list_tasks(c.conn) if x.due_date and x.due_date <= t]
    events = tasks.list_events(c.conn, t, t)
    embeds = []
    if due:
        lines = [render.task_item(c.conn, c.guild_id, x, c.today, show_status=True) for x in due]
        body = render.fit_items(lines, max_items=PAGE_SIZE, budget=3000)
        embeds.append(_embed(f"오늘까지 할 일 {len(due)}건", ui.RED, body))
    if events:
        lines = [render.event_item(c.conn, c.guild_id, e, c.today) for e in events]
        body = render.fit_items(lines, max_items=PAGE_SIZE, budget=2500)
        embeds.append(_embed("오늘 일정", ui.BLUE, body))
    if not embeds:
        embeds.append(_embed("오늘", ui.GREEN, "오늘 마감이나 일정이 없어요."))
    return Reply(embeds=embeds, rows=[*_open_select(due, "today", 0, c.today)], edit=True)


def done_picker(c: Ctx, page: int = 0) -> Reply:
    """완료할 수 있는 업무만 고르는 메뉴."""
    items = [t for t in tasks.list_tasks(c.conn) if tasks.can_modify_task(t, c.actor)]
    if not items:
        text = "완료할 수 있는 업무가 없어요. 담당자나 관리자만 완료할 수 있어요."
        return Reply(embeds=[_embed("완료 처리", ui.GRAY, text)], edit=True)
    shown, page, pages = _paged(items, page, ui.MAX_OPTIONS)
    footer = f"{page + 1}/{pages}쪽" if pages > 1 else None
    text = f"끝낸 업무를 골라 주세요. 모두 {len(items)}건이에요."
    return Reply(
        embeds=[_embed("완료 처리", ui.GREEN, text, footer)],
        rows=[
            Select(cid("finish", page), "끝낸 업무 고르기", _options(shown, c.today)),
            *_page_buttons(("done",), page, pages),
        ],
        edit=True,
    )


# --- 업무 하나 ------------------------------------------------------------------------


def task_detail(c: Ctx, task_id: int, view: str = "all", page: int = 0, note: str = "") -> Reply:
    task = tasks.get_task(c.conn, task_id)
    back = [Button("목록으로", cid("list", view, page))]
    if task is None:
        text = note or "업무를 찾을 수 없어요."
        return Reply(embeds=[_embed("업무", ui.GRAY, text)], rows=[back], edit=True)
    due = "기한 없음"
    if task.due_date:
        due = render.long_date(task.due_date)
        if task.is_open:
            due += f" · {render.due_label(task.due_date, c.today)}"
    who = ", ".join(render.safe(name, 30) for _, name in task.assignees[:10]) or "담당자 없음"
    link = render.source_link(c.conn, c.guild_id, task.source_message_ids)
    origin = (
        f"[메시지 보기]({link})" if link else "직접 등록" if task.origin == "MANUAL" else "없음"
    )
    body = [
        f"**상태** {render.STATUS_LABELS[task.status]}",
        f"**마감** {due}",
        f"**담당** {who}",
        f"**원본** {origin}",
    ]
    if task.description:
        body.append(f"\n{render.safe(task.description, 500)}")
    # /task edit에 번호가 필요해 상세 화면에만 작게 적는다.
    footer = f"업무 번호 {task.id}"
    rows: list = []
    where = (view, page)
    if not tasks.can_modify_task(task, c.actor):
        footer += " · 담당자나 관리자만 바꿀 수 있어요"
    elif task.is_open:
        buttons = [
            Button(
                label,
                cid("set", task.id, task.version, status, *where),
                style,
                disabled=task.status == status,
            )
            for status, label, style in STATUS_BUTTONS
        ]
        rows.append([*buttons, Button("수정", cid("edit", task.id, task.version, *where))])
    color = {"BLOCKED": ui.RED, "COMPLETED": ui.GREEN, "CANCELLED": ui.GRAY}.get(
        task.status, ui.BLUE
    )
    embed = _embed(render.safe(task.title, 110), color, "\n".join(body), footer)
    return Reply(note, embeds=[embed], rows=[*rows, back], edit=True)


def _require(c: Ctx, task_id: int) -> tasks.Task:
    """바꾸기 전에 지금 업무와 권한을 확인한다."""
    task = tasks.get_task(c.conn, task_id)
    if task is None:
        raise TaskError("업무를 찾을 수 없어요")
    if not tasks.can_modify_task(task, c.actor):
        raise tasks.PermissionDenied("이 업무는 담당자나 관리자만 바꿀 수 있어요")
    return task


def _finished(c: Ctx, task: tasks.Task, view: str, page: int) -> Reply:
    text = f"**{render.safe(task.title, 110)}**\n업무를 완료했어요."
    return Reply(
        embeds=[_embed("완료", ui.GREEN, text)],
        rows=[
            [
                Button("되돌리기", cid("undo", task.id, task.version, view, page), "danger"),
                Button("목록으로", cid("list", view, page)),
            ]
        ],
        edit=True,
    )


def finish(
    c: Ctx, task_id: int, version: int | None = None, view: str = "my", page: int = 0
) -> Reply:
    task = _require(c, task_id)
    if task.status == "COMPLETED":
        last = tasks.last_status_change(c.conn, task_id)
        if last is not None and last["actor_id"] == c.actor.id:
            return _finished(c, task, view, page)  # 두 번 눌렀다. 같은 화면을 다시 보여 준다.
        return task_detail(c, task_id, view, page, "이미 완료된 업무예요.")
    if version is not None and version != task.version:
        return task_detail(
            c, task_id, view, page, "그사이 업무가 바뀌어서 최신 내용을 보여 드려요."
        )
    task = tasks.update_task(
        c.conn,
        task_id,
        {"status": "COMPLETED"},
        actor=c.actor,
        now=c.now,
        expected_version=task.version,
    )
    return _finished(c, task, view, page)


def set_status(c: Ctx, task_id: int, version: int, status: str, view: str, page: int) -> Reply:
    if status == "COMPLETED":
        return finish(c, task_id, version, view, page)
    task = _require(c, task_id)
    if task.status == status:
        return task_detail(c, task_id, view, page)
    if version != task.version:
        return task_detail(
            c, task_id, view, page, "그사이 업무가 바뀌어서 최신 내용을 보여 드려요."
        )
    tasks.update_task(
        c.conn, task_id, {"status": status}, actor=c.actor, now=c.now, expected_version=version
    )
    return task_detail(c, task_id, view, page, "상태를 바꿨어요.")


def undo(c: Ctx, task_id: int, version: int, view: str, page: int) -> Reply:
    task = _require(c, task_id)
    if task.is_open and task.version == version + 1:
        last = tasks.last_status_change(c.conn, task_id)
        if last is not None and last["old_value"] == "COMPLETED":
            return task_detail(c, task_id, view, page, "완료를 되돌렸어요.")  # 두 번 눌렀다.
    try:
        tasks.undo_completion(c.conn, task_id, actor=c.actor, now=c.now, expected_version=version)
    except tasks.PermissionDenied:
        raise
    except TaskError as exc:
        return task_detail(c, task_id, view, page, str(exc))
    return task_detail(c, task_id, view, page, "완료를 되돌렸어요.")


# --- 업무 추가/수정 입력 창 --------------------------------------------------------------


def _task_modal(title: str, custom_id: str, name: str = "", due: str = "") -> Reply:
    return Reply(
        modal=Modal(
            title,
            custom_id,
            [
                Input("title", "제목", name, required=True, max_length=tasks.MAX_TITLE),
                Input("due", "마감일 (비워도 돼요)", due, DUE_HELP, max_length=20),
            ],
        )
    )


def _add_button(label: str) -> list[list[Button]]:
    return [[Button(label, cid("brief", "add"), "primary")]]


def add_submit(c: Ctx, fields: dict[str, str]) -> Reply:
    try:
        due = parse_due(fields.get("due", ""), c.today)
        task_id = tasks.create_task(
            c.conn, title=fields.get("title", ""), due_date=due, actor=c.actor, now=c.now
        )
    except tasks.PermissionDenied:
        raise
    except TaskError as exc:
        return Reply(f"등록하지 않았어요. {exc}", rows=_add_button("다시 입력"))
    assert task_id is not None
    reply = task_detail(
        c, task_id, "all", 0, "업무를 추가했어요. 담당자는 관리자가 `/task edit`로 정할 수 있어요."
    )
    reply.edit = False
    return reply


def edit_open(c: Ctx, task_id: int, version: int, view: str, page: int) -> Reply:
    task = _require(c, task_id)
    if task.version != version:
        return task_detail(
            c, task_id, view, page, "그사이 업무가 바뀌어서 최신 내용을 보여 드려요."
        )
    return _task_modal(
        "업무 수정",
        cid("save", task_id, version, view, page),
        task.title,
        task.due_date or "",
    )


def edit_submit(
    c: Ctx, task_id: int, version: int, view: str, page: int, fields: dict[str, str]
) -> Reply:
    _require(c, task_id)
    try:
        changes = {
            "title": fields.get("title", ""),
            "due_date": parse_due(fields.get("due", ""), c.today),
        }
        tasks.update_task(
            c.conn, task_id, changes, actor=c.actor, now=c.now, expected_version=version
        )
    except tasks.PermissionDenied:
        raise
    except TaskError as exc:
        return task_detail(c, task_id, view, page, f"고치지 않았어요. {exc}")
    return task_detail(c, task_id, view, page, "업무를 고쳤어요.")


# --- 검토 ---------------------------------------------------------------------------

FIELD_LABELS = {
    "title": "제목",
    "description": "설명",
    "status": "상태",
    "due_date": "마감",
    "assignees": "담당",
    "start_date": "날짜",
    "start_time": "시각",
}


def _value(key: str, value) -> str:
    if not value:
        return "없음"
    if key == "status":
        return render.STATUS_LABELS.get(value, render.safe(str(value), 20))
    if key == "assignees":
        return render.names([(str(a[0]), str(a[1])) for a in value])
    if key in ("due_date", "start_date"):
        return render.long_date(value)
    return render.safe(str(value), 200)


def _proposal_embed(c: Ctx, p: tasks.Proposal, remaining: int) -> discord.Embed:
    kind = "업무" if p.item_type == "task" else "일정"
    lines = []
    if p.kind == "create":
        title, color = f"새 {kind} 제안", ui.GREEN
        for key, label in FIELD_LABELS.items():
            if p.proposed.get(key):
                lines.append(f"**{label}** {_value(key, p.proposed[key])}")
    else:
        title, color = f"{kind} 변경 제안", ui.BLUE
        get = tasks.get_task if p.item_type == "task" else tasks.get_event
        target = get(c.conn, p.target_id, include_hidden=True)
        lines.append(f"**{render.safe(target.title, 110)}**" if target else "(대상이 없어졌어요)")
        for key, label in FIELD_LABELS.items():
            if key in p.proposed:
                before = _value(key, getattr(target, key, None))
                lines.append(f"**{label}** {before} → **{_value(key, p.proposed[key])}**")
    if p.reason:
        lines += ["", f"**이유** {render.safe(p.reason, 300)}"]
    link = render.source_link(c.conn, c.guild_id, p.source_message_ids)
    if link:
        lines.append(f"**근거** [메시지 보기]({link})")
    return _embed(title, color, "\n".join(lines), f"남은 제안 {remaining}건")


def review(c: Ctx, after: int = 0, note: str = "") -> Reply:
    """대기 중인 제안 하나. `after`보다 뒤의 것을 보여 주고 끝이면 처음으로 돌아간다."""
    check_access(c.actor, "review")
    pending = tasks.pending_proposals(c.conn)
    if not pending:
        return Reply(note, embeds=[_embed("검토", ui.GREEN, "검토할 제안이 없어요.")], edit=True)
    p = next((x for x in pending if x.id > after), pending[0])
    return Reply(
        note,
        embeds=[_proposal_embed(c, p, len(pending))],
        rows=[
            [
                Button("승인", cid("review", "approve", p.id), "success"),
                Button("반려", cid("review", "reject", p.id), "danger"),
                Button("다음", cid("review", "next", p.id), disabled=len(pending) < 2),
            ]
        ],
        edit=True,
    )


def review_decide(c: Ctx, approve: bool, proposal_id: int) -> Reply:
    check_access(c.actor, "review")
    decision, message = tasks.decide_proposal(
        c.conn, proposal_id, approve=approve, actor=c.actor, now=c.now
    )
    p = tasks.get_proposal(c.conn, proposal_id)
    if decision == tasks.Decision.ALREADY_DECIDED and p is not None:
        label = {"APPROVED": "승인", "REJECTED": "반려", "STALE": "적용 안 함"}[p.status]
        message = f"이미 처리된 제안이에요 ({label})"
    name = ""
    if p is not None:
        name = str(p.proposed.get("title") or "")
        if p.kind == "update":
            get = tasks.get_task if p.item_type == "task" else tasks.get_event
            target = get(c.conn, p.target_id, include_hidden=True)
            name = target.title if target else name
    left = tasks.pending_proposal_count(c.conn)
    text = (f"**{render.safe(name, 110)}**\n" if name else "") + message
    color = ui.GREEN if decision == tasks.Decision.APPLIED else ui.GRAY
    rows = [[Button("다음", cid("review", "next", proposal_id), "primary")]] if left else []
    return Reply(
        embeds=[_embed("검토 결과", color, text, f"남은 제안 {left}건")], rows=rows, edit=True
    )


# --- 상태와 미리보기 ---------------------------------------------------------------------

STAGE_LABELS = {"collect": "수집", "analyze": "분석", "apply": "반영", "post": "게시"}
STAGE_ICONS = {"OK": "✅", "FAILED": "❌", "RUNNING": "⏳", "SKIPPED": "➖"}
MAX_RUNS = 5


def _run_name(run_key: str) -> str:
    kind = run_key.rsplit(":", 1)[-1]
    return {"morning": "아침", "evening": "저녁"}.get(kind, "수동")


def _excluded_text(raw: str, resolution: ResolutionResult | None) -> str:
    known = {ch.id: ch.name for ch in resolution.channels} if resolution else {}
    items = [
        f"{render.safe(known.get(channel, '알 수 없는 채널'), 30)}"
        f"({REASON_LABELS.get(reason, render.safe(reason, 30))})"
        for channel, reason in json.loads(raw)
    ]
    return render.fit_lines([", ".join(items[:10])], 600) + (
        f" 외 {len(items) - 10}개" if len(items) > 10 else ""
    )


def status(c: Ctx, resolution: ResolutionResult | None) -> Reply:
    check_access(c.actor, "status")
    ok = resolution is not None and not resolution.problems
    if resolution is None:
        lines = ["Discord 설정을 아직 해석하지 못했어요."]
    elif resolution.problems:
        lines = ["설정 문제: " + "; ".join(render.safe(p, 150) for p in resolution.problems[:5])]
    else:
        lines = [
            f"**채널** 수집 {len(resolution.collected_channel_ids)}개"
            f" · 제외 {len(resolution.skipped)}개"
        ]
    lines += [
        f"**오늘 AI 호출** {collector.ai_calls_on(c.conn, c.today.isoformat())}회",
        f"**분석 대기 메시지** {len(collector.pending_messages(c.conn))}개",
        f"**검토 대기** {tasks.pending_proposal_count(c.conn)}건",
    ]
    keys = [
        r[0]
        for r in c.conn.execute(
            "SELECT run_key FROM run_log GROUP BY run_key ORDER BY MAX(id) DESC LIMIT ?",
            (MAX_RUNS,),
        )
    ]
    runs = []
    failed = False
    for i, key in enumerate(keys):
        rows = {  # 단계마다 마지막 기록만 남긴다
            r["stage"]: r
            for r in c.conn.execute("SELECT * FROM run_log WHERE run_key = ? ORDER BY id", (key,))
        }
        first = min(r["started_at"] for r in rows.values())
        at = parse_iso(first).astimezone(ZoneInfo(c.tz))
        stages = " ".join(
            f"{label} {STAGE_ICONS.get(rows[s]['status'], '❔')}"
            for s, label in STAGE_LABELS.items()
            if s in rows
        )
        runs.append(f"`{at.month}/{at.day} {at:%H:%M}` {_run_name(key)} · {stages}")
        for s, r in rows.items():
            if r["error"]:
                failed = failed or i == 0
                runs.append(f"-# {STAGE_LABELS.get(s, s)} 오류: {render.safe(r['error'], 80)}")
        if i == 0 and "collect" in rows and json.loads(rows["collect"]["excluded_channels"]):
            excluded = _excluded_text(rows["collect"]["excluded_channels"], resolution)
            runs.append(f"-# 이번에 제외: {excluded}")
    return Reply(
        embeds=[
            _embed("박봉팔 상태", ui.GREEN if ok else ui.RED, render.fit_lines(lines, 1500)),
            _embed(
                "최근 실행",
                ui.RED if failed else ui.GRAY,
                render.fit_lines(runs, 3000) if runs else "아직 실행 기록이 없어요.",
            ),
        ]
    )


def preview(c: Ctx, kind: str) -> Reply:
    """브리핑을 본인에게만 보여 준다. 게시, 실행 기록, 새 채널 안내 표시를 하지 않는다."""
    check_access(c.actor, "preview")
    return briefing.build(kind, c.conn, c.guild_id, c.now, c.tz, briefing.PREVIEW_FOOTER).message


# --- 눌린 버튼 처리 ---------------------------------------------------------------------


class BadId(Exception):
    """알 수 없는 custom_id."""


def handle(c: Ctx, custom_id: str, values: list[str], fields: dict[str, str]) -> Reply | None:
    """custom_id에 맞는 화면을 돌려준다. 우리 것이 아니거나 알 수 없으면 None."""
    prefix, _, rest = custom_id.partition(":")
    if prefix != PREFIX:
        return None
    try:
        return _route(c, rest.split(":"), values, fields)
    except BadId:
        return None


def _route(c: Ctx, parts: list[str], values: list[str], fields: dict[str, str]) -> Reply | None:
    match parts:
        case ["brief", what]:
            # 브리핑 버튼은 언제나 새 메시지로 답한다(미리보기 화면도 그대로 남는다).
            if what == "add":
                return _task_modal("업무 추가", cid("new"))
            reply = done_picker(c) if what == "done" else task_list(c, _view(what))
            reply.edit = False
            return reply
        case ["new"]:
            return add_submit(c, fields)
        case ["list", view, page]:
            return task_list(c, _view(view), _int(page))
        case ["open", view, page]:
            return task_detail(c, _int(values[0] if values else ""), _view(view), _int(page))
        case ["done", page]:
            return done_picker(c, _int(page))
        case ["finish", _page]:
            return finish(c, _int(values[0] if values else ""))
        case ["set", tid, version, state, view, page]:
            if state not in {s for s, _, _ in STATUS_BUTTONS}:
                return None
            return set_status(c, _int(tid), _int(version), state, _view(view), _int(page))
        case ["undo", tid, version, view, page]:
            return undo(c, _int(tid), _int(version), _view(view), _int(page))
        case ["edit", tid, version, view, page]:
            return edit_open(c, _int(tid), _int(version), _view(view), _int(page))
        case ["save", tid, version, view, page]:
            return edit_submit(c, _int(tid), _int(version), _view(view), _int(page), fields)
        case ["review", "next", pid]:
            return review(c, _int(pid))
        case ["review", ("approve" | "reject") as action, pid]:
            return review_decide(c, action == "approve", _int(pid))
    return None


def _view(name: str) -> str:
    if name not in LIST_VIEWS:
        raise BadId
    return name


def _int(text: str) -> int:
    if not re.fullmatch(r"-?\d{1,15}", text, re.ASCII):
        raise BadId
    return int(text)
