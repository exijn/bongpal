"""본인에게만 보이는 화면과 버튼, 선택 메뉴, 입력 창 처리.

Discord 연결에 의존하지 않는다. 화면 함수는 `Reply`를 돌려주고, `handle`은 눌린 것의 custom_id와
값을 받아 다음 화면을 돌려준다. 상태는 custom_id와 DB에만 있어서 재시작 뒤나 오래된 카드에서도
동작하며, 누를 때마다 DB를 새로 읽고 권한을 다시 확인한다.

- 채널의 카드는 여기서 고치지 않는다. 바뀐 일정 번호를 `Ctx.touched`에 넣으면 Board가 고친다.
- 수정 화면의 custom_id에는 화면을 열 때의 마지막 변경 기록 번호가 들어 있다. 그 뒤에 같은 항목이
  바뀌었으면 덮어쓰지 않고 지금 값을 보여 준다. 다른 항목이 바뀐 것은 상관없다.
- 검토는 결과 화면에 [다음]만 둔다. 승인을 빠르게 두 번 눌렀을 때 다음 제안까지 승인되지 않게 한다.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import discord

from bongpal import cards, collector, items, people, render, ui
from bongpal.cards import PREFIX, View, cid
from bongpal.commands import REASON_LABELS, check_access
from bongpal.guild import ResolutionResult
from bongpal.items import Actor, Conflict, Item, ItemError
from bongpal.timeutil import parse_iso
from bongpal.ui import Button, Input, Modal, Option, Reply, Select, UserSelect

PAGE_SIZE = 10
LOG_PAGE = 8
HISTORY_SIZE = 12
LIST_VIEWS = {"my": "내 일정", "all": "전체 일정"}
LIST_BUDGET = 3800  # embed 설명 제한 4096자
WHEN_HELP = "1/15, 내일 16:30, 2027-01-15"
NO_DEPARTMENT = "none"
FIELD_LABELS = {
    "title": "제목",
    "date": "날짜",
    "time": "시각",
    "assignees": "담당자",
    "department": "부서",
    "status": "상태",
    "hidden": "표시",
}


@dataclass
class Ctx:
    conn: sqlite3.Connection
    guild_id: str
    channel_id: str
    actor: Actor
    now: datetime
    tz: str
    # 담당자 메뉴에서 고른 사람: ID -> (닉네임, 학생회인지)
    people: dict[str, tuple[str, bool]] = field(default_factory=dict)
    touched: set[int] = field(default_factory=set)  # 카드를 고쳐야 하는 일정

    @property
    def view(self) -> View:
        return View(self.conn, self.guild_id, self.channel_id, self.now, self.tz)

    @property
    def today(self) -> date:
        return self.view.today


def parse_when(text: str, today: date) -> tuple[str | None, str | None]:
    """사람이 쓴 날짜와 시각. 빈 값은 (None, None)."""
    day, _, clock = " ".join(text.split()).partition(" ")
    if not day:
        return None, None
    found = parse_date(day, today)
    if not clock:
        return found, None
    if not re.fullmatch(r"\d{1,2}:\d{2}", clock, re.ASCII):
        raise ItemError(f"시각을 알아볼 수 없어요: {render.safe(clock, 30)} (예: 16:30)")
    return found, items.validate_time(clock)


def parse_date(text: str, today: date) -> str:
    """연도 없는 날짜는 오늘이나 그 뒤로 가장 가까운 날이다."""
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
        raise ItemError(f"달력에 없는 날짜예요: {render.safe(text, 30)}") from None
    raise ItemError(f"날짜를 알아볼 수 없어요: {render.safe(text, 30)} (예: {WHEN_HELP})")


def _embed(title: str, color: int, text: str, footer: str | None = None) -> discord.Embed:
    embed = discord.Embed(title=title, color=color, description=text)
    if footer:
        embed.set_footer(text=footer)
    return embed


def _value(c: Ctx, key: str, value) -> str:
    """변경 기록과 제안에 보이는 값."""
    if key == "hidden":
        return render.HIDDEN_LABELS.get(value, "표시")
    if key == "assignees":
        return render.names([(str(a[0]), str(a[1])) for a in value or []])
    if key == "department":
        return cards.department_name(c.conn, value)
    if not value:
        return "미정"
    if key == "status":
        return render.STATUS_LABELS.get(value, render.safe(str(value), 20))
    if key == "date":
        return render.long_date(value)
    return render.safe(str(value), 100)


def _find(c: Ctx, item_id: int) -> Item:
    item = items.get(c.conn, item_id)
    if item is None:
        raise ItemError("일정을 찾을 수 없어요")
    if item.hidden:
        c.touched.add(item_id)  # 카드가 아직 남아 있으면 지운다
        raise ItemError("목록에서 빠진 일정이에요. 관리자가 `/log`에서 되살릴 수 있어요.")
    return item


# --- 일정 목록 ------------------------------------------------------------------------


def _paged(found: list, page: int, per_page: int) -> tuple[list, int, int]:
    pages = max(1, -(-len(found) // per_page))
    page = min(max(page, 0), pages - 1)  # 그사이 줄었으면 마지막 쪽을 보여 준다
    return found[page * per_page : (page + 1) * per_page], page, pages


def _page_buttons(prefix: tuple, page: int, pages: int) -> list[list[Button]]:
    if pages < 2:
        return []
    return [
        [
            Button("이전", cid(*prefix, page - 1), disabled=page == 0),
            Button("다음", cid(*prefix, page + 1), disabled=page == pages - 1),
        ]
    ]


def item_list(c: Ctx, view: str, page: int = 0) -> Reply:
    found = items.list_items(c.conn, assignee_id=c.actor.id if view == "my" else None)
    title = LIST_VIEWS[view]
    if not found:
        text = "맡은 일정이 없어요." if view == "my" else "남은 일정이 없어요."
        return Reply(embeds=[_embed(title, ui.GREEN, text)], edit=True)
    shown, page, pages = _paged(found, page, PAGE_SIZE)
    options = []
    for i in shown:  # 선택 메뉴에는 마크다운이 적용되지 않아 글을 그대로 쓴다
        who = ", ".join(people.real_name(name) for _, name in i.assignees) or "미확인"
        about = f"{render.due_label(i.date, c.today)} · {who}"
        options.append(Option(render.plain(i.title, 90), str(i.id), render.plain(about, 90)))
    return Reply(
        embeds=[
            _embed(
                f"{title} {len(found)}건",
                ui.BLUE,
                render.fit_lines([cards.item_line(c.view, i) for i in shown], LIST_BUDGET),
                f"{page + 1}/{pages}쪽" if pages > 1 else None,
            )
        ],
        rows=[
            Select(cid("open"), "수정할 일정 고르기", options),
            *_page_buttons(("list", view), page, pages),
        ],
        edit=True,
    )


# --- 수정 화면 ------------------------------------------------------------------------


def edit_panel(c: Ctx, item_id: int, note: str = "") -> Reply:
    item = _find(c, item_id)
    base = items.last_log_id(c.conn, item_id)
    departments = people.departments(c.conn)
    options = [Option("미확인", NO_DEPARTMENT, default=item.department is None)]
    for role_id, name in list(departments.items())[: ui.MAX_OPTIONS - 1]:
        options.append(Option(render.plain(name, 90), role_id, default=role_id == item.department))
    embed = _embed(
        render.safe(item.title, 110),
        cards.COLORS[item.status],
        f"{cards.facts(c.view, item)}\n🔖 상태 {render.STATUS_LABELS[item.status]}",
    )
    return Reply(
        note,
        embeds=[embed],
        rows=[
            UserSelect(
                cid("who", item_id, base),
                "담당자 고르기 (모두 지우면 미확인)",
                [uid for uid, _ in item.assignees],
                items.MAX_ASSIGNEES,
            ),
            Select(cid("dept", item_id, base), "부서 고르기", options),
            [
                Button("제목·날짜 입력", cid("text", item_id), "primary"),
                Button("일정 아님", cid("drop", item_id), "danger"),
            ],
        ],
        edit=True,
    )


def _change(c: Ctx, item_id: int, changes: dict, base: int | None, done: str) -> Reply:
    try:
        items.update(c.conn, item_id, changes, actor=c.actor, now=c.now, base=base)
    except Conflict as exc:
        done = str(exc)
    c.touched.add(item_id)
    return edit_panel(c, item_id, done)


def set_assignees(c: Ctx, item_id: int, base: int, user_ids: list[str]) -> Reply:
    _find(c, item_id)
    members = people.members(c.conn)
    chosen = []
    for uid in user_ids:
        name, council = c.people.get(uid, (members.get(uid, ""), uid in members))
        if not council:
            return edit_panel(c, item_id, "학생회 구성원만 담당자로 정할 수 있어요.")
        chosen.append((uid, name))
    return _change(c, item_id, {"assignees": chosen}, base, "담당자를 바꿨어요.")


def set_department(c: Ctx, item_id: int, base: int, value: str) -> Reply:
    _find(c, item_id)
    if value != NO_DEPARTMENT and value not in people.departments(c.conn):
        return edit_panel(c, item_id, "지금은 없는 부서예요. 다시 골라 주세요.")
    department = None if value == NO_DEPARTMENT else value
    return _change(c, item_id, {"department": department}, base, "부서를 바꿨어요.")


def set_status(c: Ctx, item_id: int, status: str) -> None:
    _find(c, item_id)
    items.update(c.conn, item_id, {"status": status}, actor=c.actor, now=c.now)
    c.touched.add(item_id)


def reopen(c: Ctx, item_id: int) -> None:
    """끝나기 전 상태로 되돌린다."""
    if _find(c, item_id).status == "DONE":
        last = next((r for r in items.history(c.conn, item_id) if r["field"] == "status"), None)
        before = last["old_value"] if last and last["old_value"] in items.OPEN else "TODO"
        set_status(c, item_id, before)
    c.touched.add(item_id)


def drop(c: Ctx, item_id: int) -> Reply:
    item = items.get(c.conn, item_id)
    if item is None:
        raise ItemError("일정을 찾을 수 없어요")
    if item.hidden is None:
        items.update(c.conn, item_id, {"hidden": items.NOT_ITEM}, actor=c.actor, now=c.now)
    c.touched.add(item_id)
    last = next(r["id"] for r in items.history(c.conn, item_id) if r["field"] == "hidden")
    text = "목록에서 뺐어요. 같은 내용은 AI가 다시 만들지 않아요."
    return Reply(
        embeds=[_embed(render.safe(item.title, 110), ui.GRAY, text)],
        rows=[[Button("되돌리기", cid("undo", last), "danger")]],
        edit=True,
    )


# --- 제목과 날짜 입력 창 ----------------------------------------------------------------


def _modal(title: str, custom_id: str, name: str = "", when: str = "") -> Reply:
    return Reply(
        modal=Modal(
            title,
            custom_id,
            [
                Input("title", "제목", name, required=True, max_length=items.MAX_TITLE),
                Input("when", "날짜와 시각 (비워도 돼요)", when, WHEN_HELP, max_length=20),
            ],
        )
    )


def add_submit(c: Ctx, fields: dict[str, str]) -> Reply:
    try:
        day, clock = parse_when(fields.get("when", ""), c.today)
        item_id = items.create(
            c.conn, title=fields.get("title", ""), date=day, time=clock, actor=c.actor, now=c.now
        )
    except items.PermissionDenied:
        raise
    except ItemError as exc:
        again = [[Button("다시 입력", cid("add"), "primary")]]
        return Reply(f"등록하지 않았어요. {exc}", rows=again)
    assert item_id is not None
    c.touched.add(item_id)
    reply = edit_panel(c, item_id, "일정을 추가했어요. 담당자와 부서는 여기서 정할 수 있어요.")
    reply.edit = False
    return reply


def _when_text(day: str | None, clock: str | None) -> str:
    return " ".join(x for x in (day, clock) if x)


def text_open(c: Ctx, item_id: int) -> Reply:
    item = _find(c, item_id)
    base = items.last_log_id(c.conn, item_id)
    when = _when_text(item.date, item.time)
    return _modal("일정 수정", cid("save", item_id, base), item.title, when)


def text_submit(c: Ctx, item_id: int, base: int, fields: dict[str, str]) -> Reply:
    """입력 창을 연 뒤 사용자가 실제로 고친 항목만 바꾼다."""
    item = _find(c, item_id)
    opened = {k: items.value_at(c.conn, item, k, base) for k in ("title", "date", "time")}
    title = " ".join(fields.get("title", "").split())
    when = " ".join(fields.get("when", "").split())
    changes: dict = {}
    if title != opened["title"]:
        changes["title"] = title
    try:
        if when != _when_text(opened["date"], opened["time"]):
            day, clock = parse_when(when, c.today)
            changes |= {k: v for k, v in (("date", day), ("time", clock)) if v != opened[k]}
        return _change(c, item_id, changes, base, "일정을 고쳤어요." if changes else "")
    except items.PermissionDenied:
        raise
    except ItemError as exc:
        return edit_panel(c, item_id, f"고치지 않았어요. {exc}")


# --- 변경 기록 ------------------------------------------------------------------------


def _log_line(c: Ctx, row: sqlite3.Row) -> str:
    who = render.safe(c.view.who(row["actor_type"], row["actor_id"]), 20)
    head = f"`{c.view.at(row['at'])}` **{who}**"
    if row["action"] == "create":
        return f"{head} 등록"
    key = row["field"]
    if key not in FIELD_LABELS:  # 더는 쓰지 않는 항목(예전 설명)
        return f"{head} 수정"
    old, new = (_value(c, key, items.decode(key, row[k])) for k in ("old_value", "new_value"))
    return f"{head} {FIELD_LABELS[key]} {old} → {new}"


def history(c: Ctx, item_id: int, note: str = "") -> Reply:
    item = items.get(c.conn, item_id)
    if item is None:
        raise ItemError("일정을 찾을 수 없어요")
    rows = items.history(c.conn, item_id)
    lines = [_log_line(c, r) for r in rows[:HISTORY_SIZE]]
    if len(rows) > HISTORY_SIZE:
        lines.append(f"…외 {len(rows) - HISTORY_SIZE}건")
    buttons = [
        Button(f"되돌리기: {FIELD_LABELS[r['field']]}", cid("undo", r["id"]))
        for r in items.revertible(c.conn, item_id)
    ]
    embed = _embed(
        f"변경 기록 · {render.safe(item.title, 80)}",
        ui.GRAY,
        render.fit_lines(lines, LIST_BUDGET),
        "항목마다 마지막 변경만 되돌릴 수 있어요" if buttons else None,
    )
    grouped = [buttons[i : i + 5] for i in range(0, len(buttons), 5)]
    return Reply(note, embeds=[embed], rows=grouped, edit=True)


def undo(c: Ctx, log_id: int) -> Reply:
    row = c.conn.execute("SELECT item_id FROM change_log WHERE id = ?", (log_id,)).fetchone()
    if row is None:
        raise ItemError("되돌릴 기록을 찾을 수 없어요")
    try:
        items.undo(c.conn, log_id, actor=c.actor, now=c.now)
        note = "되돌렸어요."
    except Conflict as exc:
        note = str(exc)
    c.touched.add(row["item_id"])
    return history(c, row["item_id"], note)


def log(c: Ctx, page: int = 0, note: str = "") -> Reply:
    """최근 변경 전체. 빠진 일정은 여기서 되살린다."""
    check_access(c.actor, "log")
    page = max(page, 0)
    rows = items.recent_changes(c.conn, LOG_PAGE + 1, page * LOG_PAGE)
    more, rows = len(rows) > LOG_PAGE, rows[:LOG_PAGE]
    lines = []
    removed: dict[int, str] = {}
    for r in rows:
        tag = ""
        if r["hidden"]:
            tag = f" ({render.HIDDEN_LABELS[r['hidden']]})"
            removed[r["item_id"]] = r["title"]
        lines.append(f"{_log_line(c, r)}\n-# {render.safe(r['title'], 60)}{tag}")
    restore = [
        Button(render.plain(f"되살리기: {title}", 70), cid("restore", item_id, page), "success")
        for item_id, title in removed.items()
    ]
    paging = []
    if page or more:
        paging = [
            [
                Button("이전", cid("log", page - 1), disabled=page == 0),
                Button("다음", cid("log", page + 1), disabled=not more),
            ]
        ]
    return Reply(
        note,
        embeds=[
            _embed(
                "최근 변경",
                ui.GRAY,
                render.fit_lines(lines, LIST_BUDGET) if lines else "변경 기록이 없어요.",
                f"{page + 1}쪽",
            )
        ],
        rows=[*(restore[i : i + 4] for i in range(0, len(restore), 4)), *paging],
        edit=True,
    )


def restore(c: Ctx, item_id: int, page: int) -> Reply:
    check_access(c.actor, "log")
    items.update(c.conn, item_id, {"hidden": None}, actor=c.actor, now=c.now)
    c.touched.add(item_id)
    return log(c, page, "일정을 되살렸어요.")


# --- 검토 ---------------------------------------------------------------------------


def _proposal_embed(c: Ctx, p: items.Proposal, remaining: int) -> discord.Embed:
    lines = []
    if p.kind == "create":
        title, color = "새 일정 제안", ui.GREEN
        for key, label in FIELD_LABELS.items():
            if p.proposed.get(key):
                lines.append(f"**{label}** {_value(c, key, p.proposed[key])}")
    else:
        title, color = "일정 변경 제안", ui.BLUE
        target = items.get(c.conn, p.target_id, any_channel=True)
        lines.append(f"**{render.safe(target.title, 110)}**" if target else "(대상이 없어졌어요)")
        for key, label in FIELD_LABELS.items():
            if key in p.proposed:
                before = _value(c, key, getattr(target, key, None))
                lines.append(f"**{label}** {before} → **{_value(c, key, p.proposed[key])}**")
    if p.reason:
        lines += ["", f"**이유** {render.safe(p.reason, 300)}"]
    link = render.source_link(c.conn, c.guild_id, p.source_message_ids)
    if link:
        lines.append(f"**근거** [메시지 보기]({link})")
    return _embed(title, color, "\n".join(lines), f"남은 제안 {remaining}건")


def review(c: Ctx, after: int = 0, note: str = "") -> Reply:
    """대기 중인 제안 하나. `after`보다 뒤의 것을 보여 주고 끝이면 처음으로 돌아간다."""
    check_access(c.actor, "review")
    pending = items.pending_proposals(c.conn)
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
    decision, message = items.decide_proposal(
        c.conn, proposal_id, approve=approve, actor=c.actor, now=c.now
    )
    p = items.get_proposal(c.conn, proposal_id)
    name = ""
    if p is not None:
        if decision == items.Decision.ALREADY_DECIDED:
            label = {"APPROVED": "승인", "REJECTED": "반려", "STALE": "적용 안 함"}[p.status]
            message = f"이미 처리된 제안이에요 ({label})"
        if decision == items.Decision.APPLIED and p.result_item_id is not None:
            c.touched.add(p.result_item_id)
        target = items.get(c.conn, p.target_id, any_channel=True) if p.target_id else None
        name = target.title if target else str(p.proposed.get("title") or "")
    left = items.pending_proposal_count(c.conn)
    text = (f"**{render.safe(name, 110)}**\n" if name else "") + message
    color = ui.GREEN if decision == items.Decision.APPLIED else ui.GRAY
    rows = [[Button("다음", cid("review", "next", proposal_id), "primary")]] if left else []
    return Reply(
        embeds=[_embed("검토 결과", color, text, f"남은 제안 {left}건")], rows=rows, edit=True
    )


# --- 상태 ---------------------------------------------------------------------

STAGE_LABELS = {
    "people": "구성원",
    "collect": "수집",
    "analyze": "분석",
    "apply": "반영",
    "fill": "담당자 채우기",
    "board": "카드",
    "remind": "알림",
    "post": "게시",  # 예전 브리핑 기록
}
STAGE_ICONS = {"OK": "✅", "FAILED": "❌", "RUNNING": "⏳", "SKIPPED": "➖"}
MAX_RUNS = 5


def _run_name(run_key: str) -> str:
    if run_key.startswith(("start:", "daily:")):
        return "시작" if run_key.startswith("start:") else "자정"
    return {"morning": "아침", "evening": "저녁"}.get(run_key.rsplit(":", 1)[-1], "수동")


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
        f"**검토 대기** {items.pending_proposal_count(c.conn)}건",
    ]
    if fresh := collector.new_sources(c.conn, c.now - timedelta(days=7)):
        lines.append("**새로 모으는 채널** " + ", ".join(render.safe(n, 25) for n in fresh[:5]))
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


# --- 미리보기 -------------------------------------------------------------------------


def preview(c: Ctx, kind: str) -> Reply:
    """채널에 올라갈 모양을 본인에게만 보여 준다. 올리거나 기록하지 않고 버튼도 빼 둔다."""
    check_access(c.actor, "preview")
    if kind == "index":
        reply = cards.index(c.view)
    elif kind == "cards":
        shown = items.list_items(c.conn)[:5]
        reply = Reply(embeds=[e for i in shown for e in cards.card(c.view, i).embeds])
        if not shown:
            reply = Reply("남은 일정이 없어요.")
    else:
        # 다음 아침 알림
        at = c.now.astimezone(ZoneInfo(c.tz)) + timedelta(days=1)
        v = View(c.conn, c.guild_id, c.channel_id, at, c.tz)
        due = cards.due_reminders(c.conn, v.today)
        reply = cards.reminder(v, due) if due else Reply("내일 아침에는 알릴 일정이 없어요.")
    return Reply("미리보기예요. " + reply.text, reply.embeds)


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
    first = values[0] if values else ""
    match parts:
        # 채널의 카드, 목록, 알림에 달린 것. 언제나 새 메시지로 답하거나 조용히 받는다.
        case ["status", i]:
            set_status(c, _int(i), _status(first))
            return Reply(quiet=True)
        case ["ask", i]:
            set_status(c, _int(i), _status(first))
            return Reply(f"'{render.STATUS_LABELS[first]}'(으)로 바꿨어요.")
        case ["reopen", i]:
            reopen(c, _int(i))
            return Reply(quiet=True)
        case ["edit", i]:
            return _fresh(edit_panel(c, _int(i)))
        case ["history", i]:
            return _fresh(history(c, _int(i)))
        case ["add"]:
            return _modal("일정 추가", cid("new"))
        case ["list", view, page, "new"]:
            return _fresh(item_list(c, _view(view), _int(page)))
        # 본인에게만 보이는 화면에 달린 것. 그 자리에서 바꾼다.
        case ["new"]:
            return add_submit(c, fields)
        case ["list", view, page]:
            return item_list(c, _view(view), _int(page))
        case ["open"]:
            return edit_panel(c, _int(first))
        case ["who", i, base]:
            return set_assignees(c, _int(i), _int(base), values)
        case ["dept", i, base]:
            return set_department(c, _int(i), _int(base), first)
        case ["text", i]:
            return text_open(c, _int(i))
        case ["save", i, base]:
            return text_submit(c, _int(i), _int(base), fields)
        case ["drop", i]:
            return drop(c, _int(i))
        case ["undo", log_id]:
            return undo(c, _int(log_id))
        case ["log", page]:
            return log(c, _int(page))
        case ["restore", i, page]:
            return restore(c, _int(i), _int(page))
        case ["review", "next", pid]:
            return review(c, _int(pid))
        case ["review", ("approve" | "reject") as action, pid]:
            return review_decide(c, action == "approve", _int(pid))
    return None


def _fresh(reply: Reply) -> Reply:
    reply.edit = False
    return reply


def _status(value: str) -> str:
    if value not in items.STATUSES:
        raise BadId
    return value


def _view(name: str) -> str:
    if name not in LIST_VIEWS:
        raise BadId
    return name


def _int(text: str) -> int:
    if not re.fullmatch(r"-?\d{1,15}", text, re.ASCII):
        raise BadId
    return int(text)
