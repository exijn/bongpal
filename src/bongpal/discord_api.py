"""Discord REST 조회.

discord.py의 HTTP 클라이언트(`client.http`)로 원시 JSON을 받는다. 레이트 리밋 처리는 discord.py가
한다. 게이트웨이 캐시(멤버 캐시는 Members intent가 꺼져 있어 비어 있을 수 있다)에 기대지 않고 매번
REST로 확인해서 멤버 단위 permission overwrite를 놓치지 않는다.

이 모듈은 네트워크 호출이라 단위 테스트 대상이 아니다. 변환/판단 로직은 `bongpal.guild`와
`bongpal.collector`에 있고 테스트는 같은 메서드를 가진 가짜 객체로 한다.
"""

from __future__ import annotations

import discord
from discord.http import Route

PRIVATE_THREAD = 12
PUBLIC_THREAD_TYPES = frozenset({10, 11})  # 공지 스레드, 공개 스레드


class DiscordFetchError(Exception):
    """조회 실패. 메시지 삭제로 해석하면 안 된다."""

    def __init__(self, text: str, status: int = 0) -> None:
        self.status = status
        super().__init__(text)


class DiscordRest:
    def __init__(self, http: discord.http.HTTPClient) -> None:
        self._http = http

    async def _get(self, route: Route, params: dict | None = None):
        try:
            return await self._http.request(route, params=params)
        except discord.HTTPException as exc:
            # 응답 본문에는 채널 내용이 섞일 수 있으므로 상태 코드만 남긴다.
            raise DiscordFetchError(
                f"{route.method} {route.path} -> HTTP {exc.status}", exc.status
            ) from None

    async def guild_roles(self, guild_id: str) -> list[dict]:
        return await self._get(Route("GET", "/guilds/{guild_id}/roles", guild_id=guild_id))

    async def guild_channels(self, guild_id: str) -> list[dict]:
        return await self._get(Route("GET", "/guilds/{guild_id}/channels", guild_id=guild_id))

    async def active_threads(self, guild_id: str) -> list[dict]:
        data = await self._get(Route("GET", "/guilds/{guild_id}/threads/active", guild_id=guild_id))
        return [t for t in data.get("threads", []) if int(t.get("type", 0)) in PUBLIC_THREAD_TYPES]

    async def archived_public_threads(self, channel_id: str, since_iso: str) -> list[dict]:
        """`since_iso` 이후에 보관된 공개 스레드(포럼 포스트 포함)."""
        result: list[dict] = []
        before: str | None = None
        while True:
            params: dict = {"limit": 100}
            if before:
                params["before"] = before
            data = await self._get(
                Route(
                    "GET",
                    "/channels/{channel_id}/threads/archived/public",
                    channel_id=channel_id,
                ),
                params=params,
            )
            threads = data.get("threads", [])
            stop = False
            for t in threads:
                ts = (t.get("thread_metadata") or {}).get("archive_timestamp", "")
                if ts and ts < since_iso:
                    stop = True
                    continue
                if int(t.get("type", 0)) in PUBLIC_THREAD_TYPES:
                    result.append(t)
            if stop or not data.get("has_more") or not threads:
                return result
            before = (threads[-1].get("thread_metadata") or {}).get("archive_timestamp")

    async def messages_after(self, channel_id: str, after_id: str, limit: int = 100) -> list[dict]:
        """`after_id` 바로 다음 메시지들을 오래된 순으로 최대 `limit`개."""
        data = await self._get(
            Route("GET", "/channels/{channel_id}/messages", channel_id=channel_id),
            params={"after": after_id, "limit": limit},
        )
        return sorted(data, key=lambda m: int(m["id"]))

    async def members(self, guild_id: str) -> list[dict]:
        """구성원 전체. 개발자 포털의 Server Members Intent가 꺼져 있으면 HTTP 403이다."""
        result: list[dict] = []
        after = "0"
        while True:
            page = await self._get(
                Route("GET", "/guilds/{guild_id}/members", guild_id=guild_id),
                params={"limit": 1000, "after": after},
            )
            result += page
            if len(page) < 1000:
                return result
            after = max((m["user"]["id"] for m in page), key=int)

    async def member(self, guild_id: str, user_id: str) -> dict | None:
        """한 사람. Intent 없이도 조회할 수 있다. 서버에 없으면 None."""
        route = Route(
            "GET", "/guilds/{guild_id}/members/{user_id}", guild_id=guild_id, user_id=user_id
        )
        try:
            return await self._get(route)
        except DiscordFetchError as exc:
            if exc.status == 404:
                return None
            raise
