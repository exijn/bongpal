"""명령 권한, 채널 관리, 부서 관리 테스트."""

from __future__ import annotations

import pytest

from bongpal import collector, commands, items, people, render
from bongpal.items import Actor, ItemError, PermissionDenied
from tests.fakes import BOT_ID, GUILD_ID, FakeRest, ch, days_ago, msg_id, raw_message, resolution

MEMBER_ROLE = "r-member"
ADMIN_ROLE = "r-admin"


def _res(channels=None):
    return resolution(channels or [ch("out", "briefing"), ch("pub", "잡담")], member_role="운영진")


def test_actor_for_checks_guild_member_and_admin_roles() -> None:
    res = _res()
    assert commands.actor_for("u1", {MEMBER_ROLE}, res, "other-guild") is None
    assert commands.actor_for("u1", set(), res, GUILD_ID) is None
    member = commands.actor_for("u1", {MEMBER_ROLE}, res, GUILD_ID)
    assert member.is_member and not member.is_admin
    admin = commands.actor_for("u2", {ADMIN_ROLE}, res, GUILD_ID)
    assert admin.is_admin
    assert commands.actor_for("u1", set(), None, GUILD_ID) is None

    everyone = resolution([ch("out", "briefing")], member_role="everyone")
    assert commands.actor_for("u3", set(), everyone, GUILD_ID).is_member


ADMIN_COMMANDS = ["review", "log", "status", "channel", "department", "preview"]


@pytest.mark.parametrize("name", ["list", "my", "sync", "button", *ADMIN_COMMANDS])
def test_non_members_cannot_use_any_command(name) -> None:
    with pytest.raises(PermissionDenied):
        commands.check_access(None, name)


@pytest.mark.parametrize("name", ADMIN_COMMANDS)
def test_admin_only_commands(name) -> None:
    with pytest.raises(PermissionDenied):
        commands.check_access(Actor("user", "u", is_member=True), name)
    commands.check_access(Actor("user", "u", is_admin=True, is_member=True), name)


MEMBER = Actor("user", "u-alice", is_member=True)
ADMIN = Actor("user", "u-admin", is_admin=True, is_member=True)


def test_members_cannot_manage_channels_or_departments(db, now) -> None:
    with pytest.raises(PermissionDenied):
        commands.channel_exclude(db, MEMBER, now, _res(), "잡담")
    with pytest.raises(PermissionDenied):
        commands.channel_include(db, MEMBER, "잡담")
    with pytest.raises(PermissionDenied):
        commands.department_role(db, MEMBER, now, _res(), "r-member", True)
    with pytest.raises(PermissionDenied):
        commands.department_channel(db, MEMBER, now, ("pub", "잡담"), None)
    with pytest.raises(PermissionDenied):
        commands.department_list(db, MEMBER, _res())
    assert collector.list_exclusions(db) == [] and people.departments(db) == {}


def test_department_commands_change_list_mapping_and_open_items(db, now) -> None:
    res = _res()
    people.sync_departments(db, res, now)
    assert people.departments(db) == {}  # 부서처럼 생긴 역할이 없다
    db.execute(
        "INSERT INTO sources (id, top_channel_id, kind, name, state, updated_at)"
        " VALUES ('pub', 'pub', 'text', '잡담', 'ACTIVE', 'x')"
    )
    db.execute(
        "INSERT INTO messages (id, source_id, top_channel_id, author_id, author_name, content,"
        " created_at) VALUES ('1', 'pub', 'pub', 'u', 'n', 'c', 'x')"
    )
    item = items.create(db, title="현수막", source_message_ids=["1"], actor=Actor.ai(), now=now)
    with pytest.raises(ItemError):
        commands.department_channel(db, ADMIN, now, ("pub", "잡담"), "r-member")
    with pytest.raises(ItemError):
        commands.department_role(db, ADMIN, now, res, GUILD_ID, True)  # @everyone은 안 된다
    commands.department_role(db, ADMIN, now, res, "r-member", True)
    reply, changed = commands.department_channel(db, ADMIN, now, ("pub", "잡담"), "r-member")
    assert changed == {item} and "운영진" in reply.text
    assert items.get(db, item).department == "r-member"
    people.sync_departments(db, res, now)  # 다음 실행에도 사람이 정한 연결은 그대로다
    assert "운영진 · 잡담" in commands.department_list(db, ADMIN, res).text
    _, changed = commands.department_role(db, ADMIN, now, res, "r-member", False)
    assert changed == {item} and items.get(db, item).department is None


async def test_channel_exclude_stops_collection_and_purges_immediately(db, now) -> None:
    rest = FakeRest()
    at = days_ago(now, 1)
    rest.add("pub", raw_message(msg_id(at), "pub", "곧 지워질 본문", at))
    res = _res()
    await collector.collect(
        db,
        rest,
        res,
        bot_user_id=BOT_ID,
        now=now,
        backfill_days=14,
        rescan_days=7,
        retention_days=30,
    )
    tid = items.create(
        db, title="잡담에서 나온 일정", source_message_ids=[msg_id(at)], actor=Actor.ai(), now=now
    )

    reply, changed = commands.channel_exclude(db, ADMIN, now, res, "잡담")

    assert changed and "제외했어요" in reply.text
    assert db.execute("SELECT content FROM messages").fetchone()[0] is None
    assert collector.pending_messages(db) == []
    assert items.get(db, tid) is None
    assert [r["reason"] for r in collector.list_exclusions(db)] == ["COMMAND"]
    # 다음 해석부터는 DB 제외 목록이 반영된다.
    after = resolution(
        [ch("out", "briefing"), ch("pub", "잡담")], collector.excluded_ids(db), "운영진"
    )
    assert dict(after.skipped)["pub"] == "EXCLUDED"

    listing = commands.channel_list(db, ADMIN, after)
    assert "잡담" in listing.text and "명령어" in listing.text
    reply, changed = commands.channel_include(db, ADMIN, "잡담")
    assert changed and collector.list_exclusions(db) == []


def test_channel_exclude_ambiguous_or_missing_name(db, now) -> None:
    res = _res([ch("out", "briefing"), ch("a", "회의-1"), ch("b", "회의-2")])
    reply, changed = commands.channel_exclude(db, ADMIN, now, res, "회의")
    assert not changed and "여러 채널" in reply.text
    reply, changed = commands.channel_exclude(db, ADMIN, now, res, "없는")
    assert not changed and collector.list_exclusions(db) == []


def test_category_exclusion_purges_children(db, now) -> None:
    res = _res(
        [ch("out", "briefing"), ch("cat", "동아리방", 4), ch("c1", "가-방", parent_id="cat")]
    )
    db.execute(
        "INSERT INTO sources (id, top_channel_id, kind, name, state, updated_at)"
        " VALUES ('c1', 'c1', 'text', '가-방', 'ACTIVE', 'x')"
    )
    db.commit()
    commands.channel_exclude(db, ADMIN, now, res, "동아리방")
    assert db.execute("SELECT state FROM sources WHERE id = 'c1'").fetchone()[0] == "EXCLUDED"


def test_safe_text_and_fit_lines() -> None:
    assert render.safe("<#55> @here") == "<#\u200b55> @\u200bhere"
    lines = [f"줄 {i} " + "가" * 50 for i in range(200)]
    text = render.fit_lines(lines, limit=500)
    assert len(text) <= 500 and "외" in text
