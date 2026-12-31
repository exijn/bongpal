from bongpal.guild import (
    ChannelInfo,
    NameResolutionError,
    RoleInfo,
    build_resolution,
    compute_collection_plan,
    resolve_admin_role_ids,
    resolve_excluded_channel_ids,
    resolve_member_role_id,
    resolve_output_channel,
)

GUILD_ID = "1000"


def test_member_role_everyone_special_value_resolves_to_guild_id() -> None:
    assert resolve_member_role_id("everyone", roles=[], guild_id=GUILD_ID) == GUILD_ID


def test_member_role_exact_match_required() -> None:
    roles = [RoleInfo(id="1", name="학생회"), RoleInfo(id="2", name="부학생회")]
    assert resolve_member_role_id("학생회", roles, GUILD_ID) == "1"


def test_member_role_substring_does_not_falsely_match() -> None:
    roles = [RoleInfo(id="1", name="회장단"), RoleInfo(id="2", name="부회장단")]
    # "회장단"은 "부회장단"의 부분 문자열이지만 정확히 일치하는 것만 찾아야 한다.
    assert resolve_member_role_id("회장단", roles, GUILD_ID) == "1"


def test_member_role_missing_raises() -> None:
    roles = [RoleInfo(id="1", name="학생회")]
    try:
        resolve_member_role_id("없는역할", roles, GUILD_ID)
        raise AssertionError("예외가 발생해야 한다")
    except NameResolutionError as exc:
        assert exc.kind == "역할"
        assert exc.candidates == []


def test_admin_roles_all_or_nothing_on_failure() -> None:
    roles = [RoleInfo(id="1", name="회장단")]
    assert resolve_admin_role_ids(["회장단"], roles) == ["1"]
    try:
        resolve_admin_role_ids(["회장단", "없는역할"], roles)
        raise AssertionError("예외가 발생해야 한다")
    except NameResolutionError as exc:
        assert exc.name == "없는역할"


def test_output_channel_contains_match_handles_emoji_prefix() -> None:
    channels = [
        ChannelInfo(id="c1", name="🗂️ㅣtodo", type="text"),
        ChannelInfo(id="c2", name="공지", type="text"),
    ]
    result = resolve_output_channel("todo", channels)
    assert result.id == "c1"


def test_output_channel_ambiguous_raises() -> None:
    channels = [
        ChannelInfo(id="c1", name="todo-1", type="text"),
        ChannelInfo(id="c2", name="todo-2", type="text"),
    ]
    try:
        resolve_output_channel("todo", channels)
        raise AssertionError("예외가 발생해야 한다")
    except NameResolutionError as exc:
        assert sorted(exc.candidates) == ["todo-1", "todo-2"]


def test_excluded_channel_category_inheritance() -> None:
    channels = [
        ChannelInfo(id="cat1", name="기수별 채팅", type="category"),
        ChannelInfo(id="c1", name="1기", type="text", parent_id="cat1"),
        ChannelInfo(id="c2", name="2기", type="text", parent_id="cat1"),
        ChannelInfo(id="c3", name="공지", type="text"),
    ]
    excluded_ids, missing = resolve_excluded_channel_ids(["기수별"], channels)
    assert excluded_ids == {"cat1", "c1", "c2"}
    assert missing == []


def test_excluded_channel_missing_name_is_reported() -> None:
    channels = [ChannelInfo(id="c1", name="공지", type="text")]
    excluded_ids, missing = resolve_excluded_channel_ids(["없는채널"], channels)
    assert excluded_ids == set()
    assert missing == ["없는채널"]


def test_compute_collection_plan_skips_output_excluded_private_and_member_exception() -> None:
    channels = [
        ChannelInfo(id="out", name="todo", type="text"),
        ChannelInfo(id="public", name="공지", type="text"),
        ChannelInfo(id="excluded", name="회장단", type="text"),
        ChannelInfo(id="private", name="졸업식", type="text", everyone_denied=True),
        ChannelInfo(id="member-ex", name="외출제", type="text", has_member_overwrite=True),
        ChannelInfo(id="voice", name="음성채널", type="voice"),
    ]
    collected, skipped = compute_collection_plan(channels, "out", {"excluded"})

    assert [c.id for c in collected] == ["public"]
    skipped_map = dict((c.id, reason) for c, reason in skipped)
    assert skipped_map == {
        "excluded": "EXCLUDED_CHANNELS",
        "private": "VISIBILITY",
        "member-ex": "MEMBER_OVERWRITE",
    }


def _raw_role(id_: str, name: str) -> dict:
    return {"id": id_, "name": name}


def _raw_channel(
    id_: str,
    name: str,
    type_: int,
    parent_id: str | None = None,
    overwrites: list[dict] | None = None,
) -> dict:
    return {
        "id": id_,
        "name": name,
        "type": type_,
        "parent_id": parent_id,
        "permission_overwrites": overwrites or [],
    }


def test_build_resolution_end_to_end_with_fake_server_data() -> None:
    raw_roles = [_raw_role("role-member", "학생회"), _raw_role("role-admin", "회장단")]
    raw_channels = [
        _raw_channel("out", "🗂️ㅣtodo", 0),
        _raw_channel("notice", "공지", 0),
        _raw_channel(
            "president",
            "회장단",
            0,
            overwrites=[{"id": "role-member", "type": 0, "allow": "0", "deny": str(0x400)}],
        ),
        _raw_channel("cat", "기수별 채팅", 4),
        _raw_channel("gen9", "9기", 0, parent_id="cat"),
        _raw_channel(
            "weird",
            "외출제",
            0,
            overwrites=[{"id": "999999", "type": 1, "allow": "0", "deny": "0"}],
        ),
    ]

    result = build_resolution(
        guild_id=GUILD_ID,
        raw_roles=raw_roles,
        raw_channels=raw_channels,
        member_role_name="학생회",
        admin_role_names=["회장단"],
        output_channel_name="todo",
        excluded_channel_names=["기수별"],
    )

    assert result.ok
    assert result.member_role_id == "role-member"
    assert result.admin_role_ids == ["role-admin"]
    assert result.output_channel_id == "out"
    assert set(result.collected_channel_ids) == {"notice"}
    skipped_map = dict(result.skipped)
    assert skipped_map["president"] == "VISIBILITY"
    assert skipped_map["gen9"] == "EXCLUDED_CHANNELS"
    assert skipped_map["weird"] == "MEMBER_OVERWRITE"


def test_build_resolution_reports_all_problems_without_leaking_ids() -> None:
    result = build_resolution(
        guild_id=GUILD_ID,
        raw_roles=[],
        raw_channels=[],
        member_role_name="없는역할",
        admin_role_names=["없는관리자"],
        output_channel_name="todo",
        excluded_channel_names=[],
    )

    assert not result.ok
    assert any("역할" in p and "없는역할" in p for p in result.problems)
    assert any("없는관리자" in p for p in result.problems)
    assert result.collected_channel_ids == []
