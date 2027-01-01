"""슬래시 명령의 권한과 업무/채널 변경 로직. 화면과 버튼은 `panels`에 있다.

Discord 객체에 의존하지 않는 순수 함수만 둔다. `bot.py`가 상호작용에서 사용자 ID와 역할 ID를 꺼내
`actor_for`로 권한을 정하고 여기 함수를 부른다. 모든 응답은 본인에게만 보인다(ephemeral).

- 지정 서버의 학생회 역할(또는 관리자 역할)만 명령을 쓸 수 있다.
- `/review`, `/status`, `/preview`, `/channel *`은 관리자만.
- 업무 수정/완료는 담당자와 관리자만(`tasks.can_modify_task`).
"""

from __future__ import annotations

from datetime import datetime

from bongpal import collector, render, tasks
from bongpal.guild import ResolutionResult
from bongpal.tasks import Actor, PermissionDenied, TaskError
from bongpal.ui import Reply

ADMIN_ONLY = frozenset({"review", "status", "channel", "preview"})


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
