"""테스트용 가짜 Discord REST와 공용 헬퍼. 모든 이름과 ID는 가상이다."""

from __future__ import annotations

import itertools
from datetime import datetime, timedelta

from bongpal import collector, render, ui
from bongpal.cards import Posted
from bongpal.discord_api import DiscordFetchError
from bongpal.guild import build_resolution
from bongpal.timeutil import iso, snowflake_from_time

GUILD_ID = "1000"
BOT_ID = "9000"
VIEW = 0x400


def msg_id(at: datetime, n: int = 0) -> str:
    return str(int(snowflake_from_time(at)) + n)


def raw_message(
    id_: str,
    channel_id: str,
    content: str,
    at: datetime,
    author_id: str = "u-1",
    author_name: str = "가나다",
    edited: datetime | None = None,
    mentions: list[tuple[str, str]] | None = None,
    type_: int = 0,
) -> dict:
    return {
        "id": id_,
        "channel_id": channel_id,
        "type": type_,
        "content": content,
        "timestamp": iso(at),
        "edited_timestamp": iso(edited) if edited else None,
        "author": {"id": author_id, "username": author_name, "global_name": author_name},
        "mentions": [{"id": i, "username": n, "global_name": n} for i, n in (mentions or [])],
    }


class FakeRest:
    """메시지를 채널별 목록으로 들고 있는 가짜 Discord REST."""

    def __init__(self) -> None:
        self.messages: dict[str, list[dict]] = {}
        self.active: list[dict] = []
        self.archived: dict[str, list[dict]] = {}
        self.fail_channels: set[str] = set()
        self.fail_after_calls: dict[str, int] = {}  # 채널 -> 이 횟수만큼 성공한 뒤 실패
        self.calls: dict[str, int] = {}
        self.people: list[dict] = []
        self.members_intent = True
        self.on_fetch = None  # 조회 직후 부르는 훅 (테스트에서 도중 제외를 흉내 낸다)

    def add(self, channel_id: str, *msgs: dict) -> None:
        self.messages.setdefault(channel_id, []).extend(msgs)

    async def members(self, guild_id: str) -> list[dict]:
        if not self.members_intent:
            raise DiscordFetchError("GET members -> HTTP 403", 403)
        return list(self.people)

    async def member(self, guild_id: str, user_id: str) -> dict | None:
        return next((m for m in self.people if m["user"]["id"] == user_id), None)

    def add_thread(self, thread_id: str, parent_id: str, name: str, archived: bool = False) -> None:
        t = {"id": thread_id, "parent_id": parent_id, "name": name, "type": 11}
        if archived:
            self.archived.setdefault(parent_id, []).append(t)
        else:
            self.active.append(t)

    async def active_threads(self, guild_id: str) -> list[dict]:
        return list(self.active)

    async def archived_public_threads(self, channel_id: str, since_iso: str) -> list[dict]:
        if channel_id in self.fail_channels:
            raise DiscordFetchError("GET archived -> HTTP 403")
        return list(self.archived.get(channel_id, []))

    async def messages_after(self, channel_id: str, after_id: str, limit: int = 100) -> list[dict]:
        n = self.calls.get(channel_id, 0)
        self.calls[channel_id] = n + 1
        if channel_id in self.fail_channels:
            raise DiscordFetchError("GET messages -> HTTP 500")
        if channel_id in self.fail_after_calls and n >= self.fail_after_calls[channel_id]:
            raise DiscordFetchError("GET messages -> HTTP 503")
        msgs = sorted(
            (m for m in self.messages.get(channel_id, []) if int(m["id"]) > int(after_id)),
            key=lambda m: int(m["id"]),
        )
        result = msgs[:limit]
        if self.on_fetch:
            self.on_fetch(channel_id)
        return result


def ow(id_: str, type_: int = 0, allow: int = 0, deny: int = 0) -> dict:
    return {"id": id_, "type": type_, "allow": str(allow), "deny": str(deny)}


def ch(id_: str, name: str, type_: int = 0, parent_id=None, overwrites=None) -> dict:
    return {
        "id": id_,
        "name": name,
        "type": type_,
        "parent_id": parent_id,
        "permission_overwrites": overwrites or [],
    }


ROLES = [
    {"id": GUILD_ID, "name": "@everyone", "permissions": str(VIEW | 0x800)},
    {"id": "r-member", "name": "운영진", "permissions": "0"},
    {"id": "r-admin", "name": "관리팀", "permissions": "0"},
]


def resolution(channels: list[dict], excluded: set[str] | None = None, member_role="everyone"):
    return build_resolution(
        guild_id=GUILD_ID,
        raw_roles=ROLES,
        raw_channels=channels,
        member_role_name=member_role,
        admin_role_names=["관리팀"],
        output_channel_name="briefing",
        excluded_ids=excluded or set(),
    )


def person(id_: str, nick: str, roles=(), bot: bool = False) -> dict:
    return {"user": {"id": id_, "username": "x", "bot": bot}, "nick": nick, "roles": list(roles)}


class FakeBoardPort:
    """출력 채널을 메모리에 흉내 낸 포트. 메시지는 ID -> Reply."""

    def __init__(self, conn, channels: list[dict]) -> None:
        self.conn = conn
        self.channels = channels
        self.rest = FakeRest()
        self.bot_user_id = BOT_ID
        self.messages: dict[str, object] = {}
        self.ids = itertools.count(1)
        self.calls: list[tuple[str, str]] = []
        self.fail_sends = 0
        self.crash_after_send: BaseException | None = None

    async def resolve(self):
        return resolution(self.channels, collector.excluded_ids(self.conn))

    async def send(self, channel_id: str, message) -> str:
        assert channel_id == "out"
        if self.fail_sends:
            self.fail_sends -= 1
            raise RuntimeError("Discord 503")
        mid = str(next(self.ids))
        self.messages[mid] = message
        self.calls.append(("send", mid))
        if self.crash_after_send is not None:
            crash, self.crash_after_send = self.crash_after_send, None
            raise crash
        return mid

    async def edit(self, channel_id: str, message_id: str, message) -> bool:
        if message_id not in self.messages:
            return False
        self.messages[message_id] = message
        self.calls.append(("edit", message_id))
        return True

    async def delete(self, channel_id: str, message_id: str) -> None:
        self.messages.pop(message_id, None)
        self.calls.append(("delete", message_id))

    async def own_messages(self, channel_id: str) -> list[Posted]:
        return [as_posted(mid, m) for mid, m in reversed(self.messages.items())]

    def texts(self) -> list[str]:
        return [flat(m) for m in self.messages.values()]


def days_ago(now: datetime, days: float) -> datetime:
    return now - timedelta(days=days)


def flat(reply) -> str:
    """응답에서 사람이 보는 글 전부."""
    parts = [reply.text]
    for e in reply.embeds:
        parts += [e.title or "", e.description or "", e.footer.text or ""]
    return "\n".join(p for p in parts if p)


def custom_ids(reply) -> list[str]:
    out = []
    for row in reply.rows:
        out += [b.custom_id for b in row if not b.url] if isinstance(row, list) else [row.custom_id]
    return out


def as_posted(message_id: str, reply) -> Posted:
    """올린 메시지를 Discord에서 다시 읽었을 때의 모양."""
    footers = [e.footer.text for e in reply.embeds if e.footer.text]
    return Posted(message_id, reply.text, footers, custom_ids(reply))


def assert_limits(reply) -> None:
    """Discord 제한: 본문 2000, embed 제목 256/설명 4096/꼬리말 2048, 메시지 합계 6000 등."""
    assert render.size(reply.text) <= 2000 and len(reply.embeds) <= 10
    total = 0
    for e in reply.embeds:
        sizes = [render.size(x or "") for x in (e.title, e.description, e.footer.text)]
        assert sizes[0] <= 256 and sizes[1] <= 4096 and sizes[2] <= 2048
        total += sum(sizes)
    assert total <= 6000
    assert len(reply.rows) <= 5
    for row in reply.rows:
        if isinstance(row, ui.Select):
            assert 1 <= len(row.options) <= 25 and len(row.placeholder) <= 150
            assert len({o.value for o in row.options}) == len(row.options)
            assert sum(o.default for o in row.options) <= 1
            for o in row.options:
                assert 1 <= len(o.label) <= 100 and len(o.description or "") <= 100
        elif isinstance(row, ui.UserSelect):
            assert len(row.user_ids) <= row.max_values <= 25 and len(row.placeholder) <= 150
        else:
            assert 1 <= len(row) <= 5
            assert all(len(b.label) <= 80 for b in row)
    ids = custom_ids(reply)
    assert len(set(ids)) == len(ids) and all(len(i) <= 100 for i in ids)
