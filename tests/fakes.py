"""테스트용 가짜 Discord REST와 공용 헬퍼. 모든 이름과 ID는 가상이다."""

from __future__ import annotations

from datetime import datetime, timedelta

from bongpal import render, ui
from bongpal.briefing import PostedMessage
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
        self.on_fetch = None  # 조회 직후 부르는 훅 (테스트에서 도중 제외를 흉내 낸다)

    def add(self, channel_id: str, *msgs: dict) -> None:
        self.messages.setdefault(channel_id, []).extend(msgs)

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


def days_ago(now: datetime, days: float) -> datetime:
    return now - timedelta(days=days)


def flat(reply) -> str:
    """응답에서 사람이 보는 글 전부."""
    parts = [reply.text]
    for e in reply.embeds:
        parts += [e.title or "", e.description or "", e.footer.text or ""]
    return "\n".join(p for p in parts if p)


def as_posted(message) -> PostedMessage:
    """게시한 메시지를 Discord에서 다시 읽었을 때의 모양."""
    return PostedMessage(message.text, [e.footer.text for e in message.embeds if e.footer.text])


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
    ids = []
    for row in reply.rows:
        if isinstance(row, ui.Select):
            assert 1 <= len(row.options) <= 25
            ids.append(row.custom_id)
            assert len({o.value for o in row.options}) == len(row.options)
            for o in row.options:
                assert 1 <= len(o.label) <= 100 and len(o.description or "") <= 100
        else:
            assert 1 <= len(row) <= 5
            ids += [b.custom_id for b in row]
            assert all(len(b.label) <= 80 for b in row)
    assert len(set(ids)) == len(ids) and all(len(i) <= 100 for i in ids)
