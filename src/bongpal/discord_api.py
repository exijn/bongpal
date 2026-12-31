"""Discord REST API 최소 클라이언트.

이름 해석과 공개 범위 점검에 필요한 조회만 담당한다. 이 조회는 discord.py의 게이트웨이
캐시(멤버 캐시는 Members intent가 꺼져 있어 비어 있을 수 있다)에 기대지 않고 매번 REST로
직접 확인해서, 멤버 단위 permission overwrite를 놓치지 않는다.

이 모듈은 네트워크 호출이라 단위 테스트 대상이 아니다. 변환/판단 로직은 전부
`bongpal.guild`에 있고 그쪽이 테스트를 갖는다.
"""

from __future__ import annotations

import aiohttp

from bongpal.guild import ResolutionResult, build_resolution

API_BASE = "https://discord.com/api/v10"
USER_AGENT = "bongpal (https://github.com/exijn/bongpal, 0.1)"


class DiscordAPIError(Exception):
    pass


async def _get(session: aiohttp.ClientSession, token: str, path: str) -> object:
    headers = {"Authorization": f"Bot {token}", "User-Agent": USER_AGENT}
    async with session.get(f"{API_BASE}{path}", headers=headers) as resp:
        if resp.status != 200:
            body = await resp.text()
            raise DiscordAPIError(f"GET {path} -> HTTP {resp.status}: {body[:200]}")
        return await resp.json()


async def fetch_guild_roles(
    session: aiohttp.ClientSession, token: str, guild_id: str
) -> list[dict]:
    return await _get(session, token, f"/guilds/{guild_id}/roles")  # type: ignore[return-value]


async def fetch_guild_channels(
    session: aiohttp.ClientSession, token: str, guild_id: str
) -> list[dict]:
    return await _get(session, token, f"/guilds/{guild_id}/channels")  # type: ignore[return-value]


async def resolve_guild_config(
    *,
    token: str,
    guild_id: str,
    member_role_name: str,
    admin_role_names: list[str],
    output_channel_name: str,
    excluded_channel_names: list[str],
) -> ResolutionResult:
    async with aiohttp.ClientSession() as session:
        raw_roles = await fetch_guild_roles(session, token, guild_id)
        raw_channels = await fetch_guild_channels(session, token, guild_id)

    return build_resolution(
        guild_id=guild_id,
        raw_roles=raw_roles,
        raw_channels=raw_channels,
        member_role_name=member_role_name,
        admin_role_names=admin_role_names,
        output_channel_name=output_channel_name,
        excluded_channel_names=excluded_channel_names,
    )
