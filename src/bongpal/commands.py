"""슬래시 명령의 권한과 채널/부서 변경 로직. 화면과 버튼은 `panels`에 있다.

Discord 객체에 의존하지 않는 순수 함수만 둔다. `bot.py`가 상호작용에서 사용자 ID와 역할 ID를 꺼내
`actor_for`로 권한을 정하고 여기 함수를 부른다. 모든 응답은 본인에게만 보인다(ephemeral).

- 지정 서버의 학생회 역할(또는 관리자 역할)만 명령을 쓸 수 있다.
- `/review`, `/log`, `/status`, `/preview`, `/channel *`, `/department *`는 관리자만.
- 일정을 고치는 것은 학생회 구성원 누구나 할 수 있다.
"""

from __future__ import annotations

from datetime import datetime

from bongpal import collector, items, people, render
from bongpal.guild import ResolutionResult
from bongpal.items import Actor, ItemError, PermissionDenied
from bongpal.ui import Reply

ADMIN_ONLY = frozenset({"review", "log", "status", "channel", "department", "preview"})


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


# --- 부서 관리 ------------------------------------------------------------------------


def _reapply(conn, now: datetime) -> tuple[set[int], str]:
    changed = set(items.refresh_departments(conn, now, only_empty=False))
    return changed, f" 일정 {len(changed)}건의 부서를 다시 정했어요." if changed else ""


def department_role(
    conn, actor: Actor, now: datetime, resolution: ResolutionResult | None, role_id: str, add: bool
) -> tuple[Reply, set[int]]:
    """부서 역할을 넣거나 뺀다. (응답, 부서가 바뀐 일정)"""
    check_access(actor, "department")
    if resolution is None:
        raise ItemError("Discord 설정을 아직 해석하지 못했어요")
    role = next((r for r in resolution.roles if r.id == role_id), None)
    if role is None or role.managed or role.id == resolution.guild_id:
        raise ItemError("부서로 쓸 수 없는 역할이에요")
    people.set_department(conn, role.id, role.name, add)
    people.sync_departments(conn, resolution, now)
    changed, note = _reapply(conn, now)
    done = "부서로 등록했어요." if add else "부서 목록에서 뺐어요."
    return Reply(f"'{render.safe(role.name, 50)}'을(를) {done}{note}"), changed


def department_channel(
    conn, actor: Actor, now: datetime, channel: tuple[str, str], role_id: str | None
) -> tuple[Reply, set[int]]:
    """채널의 부서를 정한다. 역할이 없으면 부서 없는 채널로 둔다."""
    check_access(actor, "department")
    known = people.departments(conn)
    if role_id is not None and role_id not in known:
        raise ItemError("먼저 `/department add`로 부서로 등록해 주세요")
    people.set_channel(conn, channel[0], role_id)
    changed, note = _reapply(conn, now)
    name = known[role_id] if role_id else "부서 없음"
    text = f"'{render.safe(channel[1], 50)}' 채널을 '{render.safe(name, 50)}'(으)로 정했어요."
    return Reply(text + note), changed


def department_list(conn, actor: Actor, resolution: ResolutionResult | None) -> Reply:
    check_access(actor, "department")
    names = {c.id: c.name for c in resolution.channels} if resolution else {}
    mapped: dict[str, list[str]] = {}
    for channel_id, role_id in people.channel_departments(conn).items():
        mapped.setdefault(role_id, []).append(names.get(channel_id, "알 수 없는 채널"))
    lines = ["**부서와 채널**"]
    for role_id, name in people.departments(conn).items():
        channels = ", ".join(render.safe(n, 30) for n in sorted(mapped.get(role_id, [])))
        lines.append(f"{render.safe(name, 40)} · {channels or '연결된 채널 없음'}")
    if len(lines) == 1:
        lines.append("등록된 부서가 없어요.")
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
        raise ItemError("Discord 설정을 아직 해석하지 못했어요")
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
