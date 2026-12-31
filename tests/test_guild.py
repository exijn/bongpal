"""이름 해석과 공개 범위 판단 테스트. 모든 이름과 ID는 가상이다."""

import pytest

from bongpal.guild import (
    ADMINISTRATOR_BIT,
    VIEW_CHANNEL_BIT,
    ChannelInfo,
    NameResolutionError,
    RoleInfo,
    build_resolution,
    resolve_admin_role_ids,
    resolve_excluded_channel_ids,
    resolve_member_role_id,
    resolve_output_channel,
)

GUILD_ID = "1000"  # @everyone 역할 ID와 같다
VIEW = VIEW_CHANNEL_BIT
EVERYONE_BASE = VIEW | 0x800  # 보통 @everyone에 기본으로 있는 View + Send


# --- 이름 해석 -----------------------------------------------------------------


def test_member_role_everyone_special_value_resolves_to_guild_id() -> None:
    assert resolve_member_role_id("everyone", roles=[], guild_id=GUILD_ID) == GUILD_ID


def test_member_role_exact_match_required() -> None:
    roles = [RoleInfo(id="1", name="운영진"), RoleInfo(id="2", name="부운영진")]
    assert resolve_member_role_id("운영진", roles, GUILD_ID) == "1"


def test_member_role_missing_raises() -> None:
    with pytest.raises(NameResolutionError) as exc_info:
        resolve_member_role_id("없는역할", [RoleInfo(id="1", name="운영진")], GUILD_ID)
    assert exc_info.value.kind == "역할"
    assert exc_info.value.candidates == []


def test_member_role_duplicate_raises() -> None:
    roles = [RoleInfo(id="1", name="운영진"), RoleInfo(id="2", name="운영진")]
    with pytest.raises(NameResolutionError) as exc_info:
        resolve_member_role_id("운영진", roles, GUILD_ID)
    assert len(exc_info.value.candidates) == 2


def test_admin_roles_all_or_nothing_on_failure() -> None:
    roles = [RoleInfo(id="1", name="관리팀")]
    assert resolve_admin_role_ids(["관리팀"], roles) == ["1"]
    with pytest.raises(NameResolutionError) as exc_info:
        resolve_admin_role_ids(["관리팀", "없는역할"], roles)
    assert exc_info.value.name == "없는역할"


def test_output_channel_contains_match_handles_emoji_prefix() -> None:
    channels = [
        ChannelInfo(id="c1", name="📋ㅣbriefing", type="text"),
        ChannelInfo(id="c2", name="잡담", type="text"),
    ]
    assert resolve_output_channel("briefing", channels).id == "c1"


def test_output_channel_zero_or_many_raises() -> None:
    channels = [
        ChannelInfo(id="c1", name="briefing-1", type="text"),
        ChannelInfo(id="c2", name="briefing-2", type="text"),
    ]
    with pytest.raises(NameResolutionError) as exc_info:
        resolve_output_channel("briefing", channels)
    assert sorted(exc_info.value.candidates) == ["briefing-1", "briefing-2"]
    with pytest.raises(NameResolutionError):
        resolve_output_channel("없음", channels)


def test_excluded_category_includes_children() -> None:
    channels = [
        ChannelInfo(id="cat1", name="동아리방", type="category"),
        ChannelInfo(id="c1", name="가-방", type="text", parent_id="cat1"),
        ChannelInfo(id="c2", name="나-방", type="text", parent_id="cat1"),
        ChannelInfo(id="c3", name="잡담", type="text"),
    ]
    excluded_ids, missing = resolve_excluded_channel_ids(["동아리"], channels)
    assert excluded_ids == {"cat1", "c1", "c2"}
    assert missing == []


def test_excluded_missing_name_is_reported() -> None:
    channels = [ChannelInfo(id="c1", name="잡담", type="text")]
    excluded_ids, missing = resolve_excluded_channel_ids(["없는채널"], channels)
    assert excluded_ids == set()
    assert missing == ["없는채널"]


# --- 공개 범위 (원시 JSON으로 끝까지) -------------------------------------------


def _role(id_: str, name: str, permissions: int = 0) -> dict:
    return {"id": id_, "name": name, "permissions": str(permissions)}


def _ow(id_: str, type_: int = 0, allow: int = 0, deny: int = 0) -> dict:
    return {"id": id_, "type": type_, "allow": str(allow), "deny": str(deny)}


def _ch(id_, name, type_=0, parent_id=None, overwrites=None) -> dict:
    return {
        "id": id_,
        "name": name,
        "type": type_,
        "parent_id": parent_id,
        "permission_overwrites": overwrites or [],
    }


MEMBER = "r-member"
ADMIN = "r-admin"
OTHER = "r-other"


def _roles(admin_has_administrator: bool = False) -> list[dict]:
    return [
        _role(GUILD_ID, "@everyone", EVERYONE_BASE),
        _role(MEMBER, "운영진"),
        _role(ADMIN, "관리팀", ADMINISTRATOR_BIT if admin_has_administrator else 0),
        _role(OTHER, "손님"),
    ]


def _resolve(raw_channels, member_role="운영진", roles=None, excluded=frozenset()):
    return build_resolution(
        guild_id=GUILD_ID,
        raw_roles=roles if roles is not None else _roles(),
        raw_channels=raw_channels,
        member_role_name=member_role,
        admin_role_names=["관리팀"],
        output_channel_name="briefing",
        excluded_ids=set(excluded),
    )


# 출력 채널이 운영진 전용인 서버
MEMBER_ONLY_OUTPUT = _ch(
    "out", "briefing", overwrites=[_ow(GUILD_ID, deny=VIEW), _ow(MEMBER, allow=VIEW)]
)
# 출력 채널이 전체 공개인 서버
PUBLIC_OUTPUT = _ch("out", "briefing")


def test_public_channel_is_collected_with_named_role() -> None:
    result = _resolve([MEMBER_ONLY_OUTPUT, _ch("pub", "잡담")])
    assert result.ok
    assert result.collected_channel_ids == ["pub"]


def test_member_only_channel_is_collected_when_output_is_member_only() -> None:
    member_only = _ch("m", "회의", overwrites=[_ow(GUILD_ID, deny=VIEW), _ow(MEMBER, allow=VIEW)])
    result = _resolve([MEMBER_ONLY_OUTPUT, member_only])
    assert result.collected_channel_ids == ["m"]


def test_regression_everyone_denied_and_member_role_without_overwrite_is_skipped() -> None:
    """@everyone만 막혀 있고 학생회 역할에는 overwrite가 없는 채널은 학생회도 못 본다."""
    private = _ch("p", "비밀", overwrites=[_ow(GUILD_ID, deny=VIEW), _ow(ADMIN, allow=VIEW)])
    result = _resolve([MEMBER_ONLY_OUTPUT, private])
    assert result.collected_channel_ids == []
    assert dict(result.skipped)["p"] == "VISIBILITY"


def test_regression_same_channel_with_everyone_member_role() -> None:
    private = _ch("p", "비밀", overwrites=[_ow(GUILD_ID, deny=VIEW)])
    result = _resolve([PUBLIC_OUTPUT, private], member_role="everyone")
    assert result.collected_channel_ids == []
    assert dict(result.skipped)["p"] == "VISIBILITY"


def test_admin_only_channel_is_skipped() -> None:
    admin_only = _ch("a", "관리", overwrites=[_ow(GUILD_ID, deny=VIEW), _ow(ADMIN, allow=VIEW)])
    for member_role, output in (("운영진", MEMBER_ONLY_OUTPUT), ("everyone", PUBLIC_OUTPUT)):
        result = _resolve([output, admin_only], member_role=member_role)
        assert dict(result.skipped)["a"] == "VISIBILITY"


def test_member_only_channel_is_skipped_when_output_is_public() -> None:
    """출력 채널을 손님도 볼 수 있으면, 운영진 전용 채널 내용을 올리면 안 된다."""
    member_only = _ch("m", "회의", overwrites=[_ow(GUILD_ID, deny=VIEW), _ow(MEMBER, allow=VIEW)])
    result = _resolve([PUBLIC_OUTPUT, member_only])
    assert dict(result.skipped)["m"] == "VISIBILITY"


def test_output_open_to_another_role_requires_everyone_visibility() -> None:
    output = _ch(
        "out",
        "briefing",
        overwrites=[_ow(GUILD_ID, deny=VIEW), _ow(MEMBER, allow=VIEW), _ow(OTHER, allow=VIEW)],
    )
    member_only = _ch("m", "회의", overwrites=[_ow(GUILD_ID, deny=VIEW), _ow(MEMBER, allow=VIEW)])
    result = _resolve([output, member_only, _ch("pub", "잡담")])
    assert result.collected_channel_ids == ["pub"]
    assert dict(result.skipped)["m"] == "VISIBILITY"


def test_output_with_member_allow_overwrite_is_treated_as_open() -> None:
    output = _ch(
        "out",
        "briefing",
        overwrites=[_ow(GUILD_ID, deny=VIEW), _ow(MEMBER, allow=VIEW), _ow("u-1", 1, allow=VIEW)],
    )
    member_only = _ch("m", "회의", overwrites=[_ow(GUILD_ID, deny=VIEW), _ow(MEMBER, allow=VIEW)])
    result = _resolve([output, member_only])
    assert dict(result.skipped)["m"] == "VISIBILITY"


def test_other_role_deny_can_hide_channel_from_some_members() -> None:
    """손님 역할을 함께 가진 운영진은 이 채널을 못 본다. 운영진 모두가 볼 수 없으므로 제외."""
    ch = _ch("d", "일부금지", overwrites=[_ow(OTHER, deny=VIEW)])
    for member_role, output in (("운영진", MEMBER_ONLY_OUTPUT), ("everyone", PUBLIC_OUTPUT)):
        result = _resolve([output, ch], member_role=member_role)
        assert dict(result.skipped)["d"] == "VISIBILITY"


def test_member_role_allow_beats_other_role_deny() -> None:
    ch = _ch("d", "회의", overwrites=[_ow(OTHER, deny=VIEW), _ow(MEMBER, allow=VIEW)])
    result = _resolve([MEMBER_ONLY_OUTPUT, ch])
    assert result.collected_channel_ids == ["d"]


def test_everyone_allow_does_not_beat_role_deny() -> None:
    ch = _ch("d", "x", overwrites=[_ow(GUILD_ID, allow=VIEW), _ow(OTHER, deny=VIEW)])
    result = _resolve([PUBLIC_OUTPUT, ch], member_role="everyone")
    assert dict(result.skipped)["d"] == "VISIBILITY"


def test_administrator_role_overwrites_are_ignored() -> None:
    roles = _roles(admin_has_administrator=True)
    ch = _ch("d", "x", overwrites=[_ow(ADMIN, deny=VIEW)])  # 관리자에게는 의미 없는 deny
    output = _ch("out", "briefing", overwrites=[_ow(ADMIN, allow=VIEW)])
    result = _resolve([output, ch], member_role="everyone", roles=roles)
    assert result.collected_channel_ids == ["d"]


def test_member_role_base_permission_without_view_and_everyone_denied() -> None:
    """@everyone 기본 권한에 View가 없고 운영진 역할 기본 권한에 View가 있으면 보인다."""
    roles = [
        _role(GUILD_ID, "@everyone", 0),
        _role(MEMBER, "운영진", VIEW),
        _role(ADMIN, "관리팀"),
    ]
    output = _ch("out", "briefing")
    result = _resolve([output, _ch("c", "회의")], roles=roles)
    assert result.collected_channel_ids == ["c"]


def test_member_overwrite_channel_is_skipped() -> None:
    ch = _ch("w", "개인예외", overwrites=[_ow("u-9", 1, deny=VIEW)])
    result = _resolve([MEMBER_ONLY_OUTPUT, ch])
    assert dict(result.skipped)["w"] == "MEMBER_OVERWRITE"


def test_category_exclusion_is_inherited_and_category_overwrites_do_not_apply() -> None:
    channels = [
        MEMBER_ONLY_OUTPUT,
        _ch("cat", "동아리방", 4, overwrites=[_ow(GUILD_ID, deny=VIEW)]),
        _ch("child", "가-방", 0, parent_id="cat"),
        _ch("cat2", "공용", 4),
        _ch("child2", "나-방", 0, parent_id="cat2"),
    ]
    result = _resolve(channels, excluded={"cat"})
    assert result.collected_channel_ids == ["child2"]
    assert dict(result.skipped)["child"] == "EXCLUDED"


def test_channel_that_becomes_private_is_skipped_on_next_resolution() -> None:
    before = _resolve([MEMBER_ONLY_OUTPUT, _ch("c", "회의")])
    assert before.collected_channel_ids == ["c"]
    after = _resolve([MEMBER_ONLY_OUTPUT, _ch("c", "회의", overwrites=[_ow(GUILD_ID, deny=VIEW)])])
    assert after.collected_channel_ids == []
    assert dict(after.skipped)["c"] == "VISIBILITY"


def test_voice_and_output_channel_are_never_collected() -> None:
    result = _resolve([MEMBER_ONLY_OUTPUT, _ch("v", "음성", 2), _ch("pub", "잡담")])
    assert result.collected_channel_ids == ["pub"]


def test_build_resolution_reports_all_problems() -> None:
    result = build_resolution(
        guild_id=GUILD_ID,
        raw_roles=[],
        raw_channels=[],
        member_role_name="없는역할",
        admin_role_names=["없는관리자"],
        output_channel_name="briefing",
        excluded_ids=set(),
    )
    assert not result.ok
    assert any("없는역할" in p for p in result.problems)
    assert any("없는관리자" in p for p in result.problems)
    assert any("출력 채널" in p for p in result.problems)
    assert result.collected_channel_ids == []
