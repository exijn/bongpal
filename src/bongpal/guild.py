"""Discord 이름 해석과 채널 공개 범위 판단.

discord.py나 네트워크에 의존하지 않는 순수 로직만 둔다. 실제 Discord REST 응답(JSON)을
입력으로 받아 변환하는 어댑터 함수도 여기 포함하지만, 네트워크 호출 자체는
`bongpal.discord_api`에 있다. 그래서 이 모듈은 전부 가짜 데이터만으로 단위 테스트할 수 있다.

## 공개 범위 판단

소스 채널은 "출력 채널을 볼 수 있는 모든 사람이 소스 채널도 볼 수 있을 때"만 수집한다. 멤버 목록
(Server Members intent)이 없으므로 역할 조합 전체에 대해 보수적으로 판단하고, 확신할 수 없으면
수집하지 않는다.

Discord 실효 권한 계산(채널 단위):

1. base = @everyone 역할 권한 | 멤버가 가진 모든 역할 권한. ADMINISTRATOR면 모든 권한.
2. @everyone overwrite: base &= ~deny; base |= allow
3. 역할 overwrite: 멤버가 가진 역할들의 deny를 모두 모아 빼고, allow를 모두 모아 더한다.
4. 멤버 overwrite: deny 빼고 allow 더한다.

카테고리의 overwrite는 실행 시점에 상속되지 않는다(동기화는 채널 overwrite를 복사하는 것뿐).
그래서 채널 자신의 overwrite만 본다.
"""

from __future__ import annotations

from dataclasses import dataclass, field

VIEW_CHANNEL_BIT = 0x400  # Permissions.view_channel
ADMINISTRATOR_BIT = 0x8  # Permissions.administrator

TEXTY_TYPES = frozenset({"text", "announcement", "forum"})
CATEGORY_TYPE = "category"

_CHANNEL_TYPE_MAP = {0: "text", 5: "announcement", 15: "forum", 4: "category"}

OVERWRITE_ROLE = 0
OVERWRITE_MEMBER = 1


@dataclass(frozen=True)
class RoleInfo:
    id: str
    name: str
    permissions: int = 0
    managed: bool = False  # 봇이나 연동 서비스가 만든 역할


@dataclass(frozen=True)
class Overwrite:
    id: str
    type: int  # 0 = 역할, 1 = 멤버
    allow: int = 0
    deny: int = 0


@dataclass(frozen=True)
class ChannelInfo:
    id: str
    name: str
    type: str
    parent_id: str | None = None
    overwrites: tuple[Overwrite, ...] = field(default_factory=tuple)

    @property
    def has_member_overwrite(self) -> bool:
        return any(ow.type == OVERWRITE_MEMBER for ow in self.overwrites)


@dataclass
class ResolutionResult:
    guild_id: str
    member_role_id: str | None
    admin_role_ids: list[str]
    output_channel_id: str | None
    collected_channel_ids: list[str]
    skipped: list[tuple[str, str]]  # (channel_id, 사유)
    problems: list[str]  # 이름 해석 실패(한글, 이름만 - ID/토큰 없음)
    channels: list[ChannelInfo] = field(default_factory=list)
    roles: list[RoleInfo] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def channel(self, channel_id: str) -> ChannelInfo | None:
        for c in self.channels:
            if c.id == channel_id:
                return c
        return None


class NameResolutionError(Exception):
    def __init__(self, kind: str, name: str, candidates: list[str]) -> None:
        self.kind = kind
        self.name = name
        self.candidates = candidates
        detail = f"{len(candidates)}개 매칭: {candidates}" if candidates else "매칭 없음"
        super().__init__(f"{kind} 이름 '{name}' 해석 실패 - {detail}")


def _unique_exact(name: str, items, key):
    needle = name.strip().lower()
    matches = [item for item in items if key(item).strip().lower() == needle]
    if len(matches) != 1:
        return None, [key(m) for m in matches]
    return matches[0], None


def _unique_contains(name: str, items, key):
    needle = name.strip().lower()
    matches = [item for item in items if needle in key(item).lower()]
    if len(matches) != 1:
        return None, [key(m) for m in matches]
    return matches[0], None


def resolve_member_role_id(member_role_name: str, roles: list[RoleInfo], guild_id: str) -> str:
    if member_role_name.strip().lower() == "everyone":
        return guild_id
    match, candidates = _unique_exact(member_role_name, roles, key=lambda r: r.name)
    if match is None:
        raise NameResolutionError("역할", member_role_name, candidates or [])
    return match.id


def resolve_admin_role_ids(admin_role_names: list[str], roles: list[RoleInfo]) -> list[str]:
    ids: list[str] = []
    for name in admin_role_names:
        match, candidates = _unique_exact(name, roles, key=lambda r: r.name)
        if match is None:
            raise NameResolutionError("관리자 역할", name, candidates or [])
        ids.append(match.id)
    return ids


def resolve_output_channel(output_channel_name: str, channels: list[ChannelInfo]) -> ChannelInfo:
    candidates = [c for c in channels if c.type in ("text", "announcement")]
    match, names = _unique_contains(output_channel_name, candidates, key=lambda c: c.name)
    if match is None:
        raise NameResolutionError("출력 채널", output_channel_name, names or [])
    return match


def match_exclusion_names(
    excluded_channel_names: list[str], channels: list[ChannelInfo]
) -> tuple[list[ChannelInfo], list[str]]:
    """제외 이름마다 이름에 그 문자열이 들어간 채널/카테고리를 찾는다(최초 seed용).

    매칭이 0개인 이름은 missing으로 돌려준다(호출자가 수집을 거부한다). 여러 개면 모두 제외한다.
    """
    matched: dict[str, ChannelInfo] = {}
    missing: list[str] = []
    for name in excluded_channel_names:
        needle = name.strip().lower()
        hits = [c for c in channels if needle in c.name.lower()]
        if not hits:
            missing.append(name)
        for c in hits:
            matched[c.id] = c
    return list(matched.values()), missing


def expand_exclusions(excluded_ids: set[str], channels: list[ChannelInfo]) -> set[str]:
    """제외 ID 집합에 카테고리가 있으면 지금 그 카테고리에 속한 채널까지 넓힌다."""
    expanded = set(excluded_ids)
    for c in channels:
        if c.parent_id and c.parent_id in excluded_ids:
            expanded.add(c.id)
    return expanded


def resolve_excluded_channel_ids(
    excluded_channel_names: list[str], channels: list[ChannelInfo]
) -> tuple[set[str], list[str]]:
    matched, missing = match_exclusion_names(excluded_channel_names, channels)
    return expand_exclusions({c.id for c in matched}, channels), missing


# --- 실효 권한 ---------------------------------------------------------------


@dataclass(frozen=True)
class PermissionContext:
    guild_id: str  # @everyone 역할 ID와 같다
    role_permissions: dict[str, int]  # 역할 ID -> 기본 권한

    def is_admin_role(self, role_id: str) -> bool:
        return bool(self.role_permissions.get(role_id, 0) & ADMINISTRATOR_BIT)


def _overwrite_for(channel: ChannelInfo, target_id: str, target_type: int) -> Overwrite | None:
    for ow in channel.overwrites:
        if ow.id == target_id and ow.type == target_type:
            return ow
    return None


def guaranteed_viewable(channel: ChannelInfo, ctx: PermissionContext, holder: str | None) -> bool:
    """`holder` 역할을 가진(None이면 아무 역할도 없는) 모든 멤버가 채널을 볼 수 있는지.

    멤버가 다른 역할을 더 가질 수 있으므로 최악의 조합을 가정한다. 다른 역할은 기본 권한을 더할 수는
    있어도 빼지는 못하지만, 그 역할의 deny overwrite는 시야를 막을 수 있다. 그래서 관리자 권한이
    없는 모든 역할의 deny를 한꺼번에 적용하고, allow는 `holder` 자신의 것만 인정한다.
    멤버 단위 overwrite는 고려하지 않는다(그런 채널은 호출자가 따로 제외한다).
    """
    everyone_id = ctx.guild_id
    base = ctx.role_permissions.get(everyone_id, 0)
    if holder is not None and holder != everyone_id:
        base |= ctx.role_permissions.get(holder, 0)
    if base & ADMINISTRATOR_BIT:
        return True

    perms = base
    ev = _overwrite_for(channel, everyone_id, OVERWRITE_ROLE)
    if ev is not None:
        perms = (perms & ~ev.deny) | ev.allow

    worst_deny = 0
    for ow in channel.overwrites:
        if ow.type != OVERWRITE_ROLE or ow.id == everyone_id:
            continue
        if ctx.is_admin_role(ow.id):
            continue
        worst_deny |= ow.deny

    holder_allow = 0
    if holder is not None and holder != everyone_id:
        own = _overwrite_for(channel, holder, OVERWRITE_ROLE)
        if own is not None:
            holder_allow = own.allow

    perms = (perms & ~worst_deny) | holder_allow
    return bool(perms & VIEW_CHANNEL_BIT)


def may_be_viewed_without(channel: ChannelInfo, ctx: PermissionContext, role_id: str) -> bool:
    """`role_id`가 없는(관리자도 아닌) 멤버 중 누군가 채널을 볼 수도 있는지. 애매하면 True."""
    everyone_id = ctx.guild_id
    if role_id == everyone_id:
        return False  # 모든 멤버가 @everyone을 가진다

    for ow in channel.overwrites:
        if ow.type == OVERWRITE_MEMBER and ow.allow & VIEW_CHANNEL_BIT:
            return True
        if (
            ow.type == OVERWRITE_ROLE
            and ow.id != role_id
            and not ctx.is_admin_role(ow.id)
            and ow.allow & VIEW_CHANNEL_BIT
        ):
            return True

    ev = _overwrite_for(channel, everyone_id, OVERWRITE_ROLE)
    if ev is not None and ev.deny & VIEW_CHANNEL_BIT:
        return False  # 기본 권한의 VIEW는 @everyone deny로 모두 막힌다

    # @everyone 단계에서 막히지 않으므로 VIEW를 기본 권한으로 가진 역할이면 볼 수 있다.
    for rid, perms in ctx.role_permissions.items():
        if rid == role_id or perms & ADMINISTRATOR_BIT:
            continue
        if perms & VIEW_CHANNEL_BIT:
            return True
    return False


def audience_role(output: ChannelInfo, ctx: PermissionContext, member_role_id: str) -> str | None:
    """출력 채널 시청자가 모두 갖는다고 확신할 수 있는 역할. 확신할 수 없으면 None(=아무나)."""
    if member_role_id == ctx.guild_id:
        return None
    if may_be_viewed_without(output, ctx, member_role_id):
        return None
    return member_role_id


def source_visibility_reason(
    source: ChannelInfo, ctx: PermissionContext, audience: str | None
) -> str | None:
    """수집해도 되면 None, 아니면 제외 사유."""
    if source.has_member_overwrite:
        return "MEMBER_OVERWRITE"
    if not guaranteed_viewable(source, ctx, audience):
        return "VISIBILITY"
    return None


def compute_collection_plan(
    channels: list[ChannelInfo],
    output_channel_id: str,
    excluded_ids: set[str],
    ctx: PermissionContext,
    member_role_id: str,
) -> tuple[list[ChannelInfo], list[tuple[ChannelInfo, str]]]:
    by_id = {c.id: c for c in channels}
    output = by_id[output_channel_id]
    audience = audience_role(output, ctx, member_role_id)
    expanded = expand_exclusions(excluded_ids, channels)

    collected: list[ChannelInfo] = []
    skipped: list[tuple[ChannelInfo, str]] = []
    for c in channels:
        if c.type not in TEXTY_TYPES:
            continue
        if c.id == output_channel_id:
            continue
        if c.id in expanded:
            skipped.append((c, "EXCLUDED"))
            continue
        reason = source_visibility_reason(c, ctx, audience)
        if reason is not None:
            skipped.append((c, reason))
        else:
            collected.append(c)
    return collected, skipped


# --- Discord REST JSON 어댑터 -------------------------------------------------


def role_from_json(raw: dict) -> RoleInfo:
    return RoleInfo(
        id=str(raw["id"]),
        name=raw["name"],
        permissions=int(raw.get("permissions", 0)),
        managed=bool(raw.get("managed", False)),
    )


def overwrite_from_json(raw: dict) -> Overwrite:
    return Overwrite(
        id=str(raw["id"]),
        type=int(raw.get("type", -1)),
        allow=int(raw.get("allow", 0)),
        deny=int(raw.get("deny", 0)),
    )


def channel_from_json(raw: dict) -> ChannelInfo:
    parent_id = raw.get("parent_id")
    return ChannelInfo(
        id=str(raw["id"]),
        name=raw.get("name") or "",
        type=_CHANNEL_TYPE_MAP.get(int(raw["type"]), "other"),
        parent_id=str(parent_id) if parent_id else None,
        overwrites=tuple(overwrite_from_json(o) for o in raw.get("permission_overwrites", [])),
    )


def build_resolution(
    *,
    guild_id: str,
    raw_roles: list[dict],
    raw_channels: list[dict],
    member_role_name: str,
    admin_role_names: list[str],
    output_channel_name: str,
    excluded_ids: set[str],
) -> ResolutionResult:
    """원시 Discord JSON과 설정을 받아 전체 해석 결과를 한 번에 계산한다.

    `excluded_ids`는 DB의 제외 목록(채널 또는 카테고리 ID)이다. 역할이나 출력 채널 해석이
    실패하면 공개 범위를 판단할 수 없으므로 수집 계획은 비워 둔다.
    """
    problems: list[str] = []
    roles = [role_from_json(r) for r in raw_roles]
    channels = [channel_from_json(c) for c in raw_channels]
    ctx = PermissionContext(
        guild_id=guild_id, role_permissions={r.id: r.permissions for r in roles}
    )

    member_role_id: str | None = None
    try:
        member_role_id = resolve_member_role_id(member_role_name, roles, guild_id)
    except NameResolutionError as exc:
        problems.append(str(exc))

    admin_role_ids: list[str] = []
    try:
        admin_role_ids = resolve_admin_role_ids(admin_role_names, roles)
    except NameResolutionError as exc:
        problems.append(str(exc))

    output_channel_id: str | None = None
    try:
        output_channel_id = resolve_output_channel(output_channel_name, channels).id
    except NameResolutionError as exc:
        problems.append(str(exc))

    collected_ids: list[str] = []
    skipped_pairs: list[tuple[str, str]] = []
    if member_role_id is not None and output_channel_id is not None:
        collected, skipped = compute_collection_plan(
            channels, output_channel_id, excluded_ids, ctx, member_role_id
        )
        collected_ids = [c.id for c in collected]
        skipped_pairs = [(c.id, reason) for c, reason in skipped]

    return ResolutionResult(
        guild_id=guild_id,
        member_role_id=member_role_id,
        admin_role_ids=admin_role_ids,
        output_channel_id=output_channel_id,
        collected_channel_ids=collected_ids,
        skipped=skipped_pairs,
        problems=problems,
        channels=channels,
        roles=roles,
    )
