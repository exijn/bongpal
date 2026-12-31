"""Discord 이름 해석과 채널 공개 범위 판단.

discord.py나 네트워크에 의존하지 않는 순수 로직만 둔다. 실제 Discord REST 응답(JSON)을
입력으로 받아 변환하는 어댑터 함수도 여기 포함하지만, 네트워크 호출 자체는
`bongpal.discord_api`에 있다. 그래서 이 모듈은 전부 가짜 데이터만으로 단위 테스트할 수 있다.
"""

from __future__ import annotations

from dataclasses import dataclass

VIEW_CHANNEL_BIT = 0x400  # Discord Permissions.view_channel

TEXTY_TYPES = frozenset({"text", "announcement", "forum"})
CATEGORY_TYPE = "category"

_CHANNEL_TYPE_MAP = {0: "text", 5: "announcement", 15: "forum", 4: "category"}


@dataclass(frozen=True)
class RoleInfo:
    id: str
    name: str


@dataclass(frozen=True)
class ChannelInfo:
    id: str
    name: str
    type: str
    parent_id: str | None = None
    everyone_denied: bool = False
    has_member_overwrite: bool = False


@dataclass
class ResolutionResult:
    guild_id: str
    member_role_id: str | None
    admin_role_ids: list[str]
    output_channel_id: str | None
    collected_channels: list[ChannelInfo]
    skipped: list[tuple[str, str]]  # (channel_id, 사유)
    problems: list[str]  # 이름 해석 실패(한글, 이름만 - ID/토큰 없음)

    @property
    def collected_channel_ids(self) -> list[str]:
        return [c.id for c in self.collected_channels]

    @property
    def ok(self) -> bool:
        return not self.problems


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
    candidates = [c for c in channels if c.type in TEXTY_TYPES]
    match, names = _unique_contains(output_channel_name, candidates, key=lambda c: c.name)
    if match is None:
        raise NameResolutionError("출력 채널", output_channel_name, names or [])
    return match


def resolve_excluded_channel_ids(
    excluded_channel_names: list[str], channels: list[ChannelInfo]
) -> tuple[set[str], list[str]]:
    """제외 이름별로 매칭된 채널/카테고리를 제외 집합에 넣는다(카테고리는 하위 채널도 포함).

    매칭이 0개인 이름은 missing으로 반환한다(호출자가 거부 처리한다). 매칭이 여러 개면 더
    안전한 쪽으로 모두 제외한다.
    """
    by_parent: dict[str, list[ChannelInfo]] = {}
    for c in channels:
        if c.parent_id:
            by_parent.setdefault(c.parent_id, []).append(c)

    excluded_ids: set[str] = set()
    missing: list[str] = []
    for name in excluded_channel_names:
        needle = name.strip().lower()
        matches = [c for c in channels if needle in c.name.lower()]
        if not matches:
            missing.append(name)
            continue
        for c in matches:
            excluded_ids.add(c.id)
            if c.type == CATEGORY_TYPE:
                for child in by_parent.get(c.id, []):
                    excluded_ids.add(child.id)
    return excluded_ids, missing


def compute_collection_plan(
    channels: list[ChannelInfo], output_channel_id: str, excluded_ids: set[str]
) -> tuple[list[ChannelInfo], list[tuple[ChannelInfo, str]]]:
    collected: list[ChannelInfo] = []
    skipped: list[tuple[ChannelInfo, str]] = []
    for c in channels:
        if c.type not in TEXTY_TYPES:
            continue
        if c.id == output_channel_id:
            continue
        if c.id in excluded_ids:
            skipped.append((c, "EXCLUDED_CHANNELS"))
        elif c.everyone_denied:
            skipped.append((c, "VISIBILITY"))
        elif c.has_member_overwrite:
            skipped.append((c, "MEMBER_OVERWRITE"))
        else:
            collected.append(c)
    return collected, skipped


# --- Discord REST JSON 어댑터 -------------------------------------------------


def role_from_json(raw: dict) -> RoleInfo:
    return RoleInfo(id=str(raw["id"]), name=raw["name"])


def _deny_view(overwrites: list[dict], target_id: str, target_type: int) -> bool | None:
    for ow in overwrites:
        if str(ow.get("id")) == target_id and int(ow.get("type", -1)) == target_type:
            return bool(int(ow.get("deny", 0)) & VIEW_CHANNEL_BIT)
    return None


def _has_member_overwrite(overwrites: list[dict]) -> bool:
    return any(int(ow.get("type", -1)) == 1 for ow in overwrites)


def channel_from_json(raw: dict, by_id: dict[str, dict], member_role_id: str) -> ChannelInfo:
    """`raw`는 Discord `/guilds/{id}/channels` 응답의 채널 하나. `by_id`는 같은 길드의
    전체 채널을 id로 찾을 수 있는 맵이다(카테고리 상속 계산에 필요)."""
    own_overwrites = raw.get("permission_overwrites", [])
    own_deny = _deny_view(own_overwrites, member_role_id, target_type=0)
    if own_deny is None:
        parent = by_id.get(str(raw.get("parent_id"))) if raw.get("parent_id") else None
        if parent is not None:
            parent_deny = _deny_view(
                parent.get("permission_overwrites", []), member_role_id, target_type=0
            )
            own_deny = bool(parent_deny) if parent_deny is not None else False
        else:
            own_deny = False

    parent_id = raw.get("parent_id")
    return ChannelInfo(
        id=str(raw["id"]),
        name=raw["name"],
        type=_CHANNEL_TYPE_MAP.get(raw["type"], "other"),
        parent_id=str(parent_id) if parent_id else None,
        everyone_denied=bool(own_deny),
        has_member_overwrite=_has_member_overwrite(own_overwrites),
    )


def build_resolution(
    *,
    guild_id: str,
    raw_roles: list[dict],
    raw_channels: list[dict],
    member_role_name: str,
    admin_role_names: list[str],
    output_channel_name: str,
    excluded_channel_names: list[str],
) -> ResolutionResult:
    """원시 Discord JSON과 설정 이름들을 받아 전체 해석 결과를 한 번에 계산한다.

    역할 해석이 실패하면(모호하거나 없음) 공개 범위를 역할 기준으로 판단할 수 없으므로
    채널 수집 계획은 비워 둔다 - 어차피 `problems`가 비어 있지 않으면 호출자가 실제 수집을
    시작하지 않는다.
    """
    problems: list[str] = []
    roles = [role_from_json(r) for r in raw_roles]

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

    collected_channels: list[ChannelInfo] = []
    skipped_pairs: list[tuple[str, str]] = []
    output_channel_id: str | None = None

    if member_role_id is not None:
        by_id = {str(c["id"]): c for c in raw_channels}
        channels = [channel_from_json(c, by_id, member_role_id) for c in raw_channels]

        try:
            output_channel = resolve_output_channel(output_channel_name, channels)
            output_channel_id = output_channel.id
        except NameResolutionError as exc:
            problems.append(str(exc))

        excluded_ids, missing = resolve_excluded_channel_ids(excluded_channel_names, channels)
        for name in missing:
            problems.append(f"EXCLUDED_CHANNELS 항목 '{name}' 매칭 채널 없음")

        if output_channel_id is not None:
            collected, skipped = compute_collection_plan(channels, output_channel_id, excluded_ids)
            collected_channels = collected
            skipped_pairs = [(c.id, reason) for c, reason in skipped]

    return ResolutionResult(
        guild_id=guild_id,
        member_role_id=member_role_id,
        admin_role_ids=admin_role_ids,
        output_channel_id=output_channel_id,
        collected_channels=collected_channels,
        skipped=skipped_pairs,
        problems=problems,
    )
