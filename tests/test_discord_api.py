"""DiscordRest의 응답 변환 테스트. discord.py HTTP 클라이언트 대신 가짜 객체를 쓴다."""

from types import SimpleNamespace

import discord
import pytest

from bongpal.discord_api import DiscordFetchError, DiscordRest


class FakeHttp:
    def __init__(self, responses):
        self.responses = responses
        self.requests = []

    async def request(self, route, params=None):
        self.requests.append((route.path, params))
        result = self.responses[route.path]
        if callable(result):
            return result(params)
        if isinstance(result, Exception):
            raise result
        return result


async def test_active_threads_excludes_private_threads() -> None:
    http = FakeHttp(
        {
            "/guilds/{guild_id}/threads/active": {
                "threads": [
                    {"id": "1", "type": 11, "parent_id": "c"},
                    {"id": "2", "type": 12, "parent_id": "c"},
                    {"id": "3", "type": 10, "parent_id": "c"},
                ]
            }
        }
    )
    threads = await DiscordRest(http).active_threads("g")
    assert [t["id"] for t in threads] == ["1", "3"]


async def test_archived_threads_paginate_until_since() -> None:
    def page(params):
        if params.get("before") is None:
            return {
                "has_more": True,
                "threads": [
                    {"id": "a", "type": 11, "thread_metadata": {"archive_timestamp": "2026-11-30"}},
                    {"id": "p", "type": 12, "thread_metadata": {"archive_timestamp": "2026-11-29"}},
                ],
            }
        return {
            "has_more": True,
            "threads": [
                {"id": "b", "type": 11, "thread_metadata": {"archive_timestamp": "2026-11-25"}},
                {"id": "old", "type": 11, "thread_metadata": {"archive_timestamp": "2026-11-01"}},
            ],
        }

    http = FakeHttp({"/channels/{channel_id}/threads/archived/public": page})
    threads = await DiscordRest(http).archived_public_threads("c", "2026-11-20")
    assert [t["id"] for t in threads] == ["a", "b"]
    assert len(http.requests) == 2


async def test_messages_after_returns_oldest_first() -> None:
    http = FakeHttp({"/channels/{channel_id}/messages": [{"id": "30"}, {"id": "10"}, {"id": "20"}]})
    msgs = await DiscordRest(http).messages_after("c", "5")
    assert [m["id"] for m in msgs] == ["10", "20", "30"]
    assert http.requests[0][1] == {"after": "5", "limit": 100}


async def test_http_error_becomes_fetch_error_without_body() -> None:
    response = SimpleNamespace(status=403, reason="Forbidden")
    error = discord.HTTPException(response, {"message": "비밀 본문", "code": 50001})
    http = FakeHttp({"/channels/{channel_id}/messages": error})
    with pytest.raises(DiscordFetchError) as exc_info:
        await DiscordRest(http).messages_after("c", "5")
    assert "403" in str(exc_info.value)
    assert "비밀 본문" not in str(exc_info.value)
