"""Discord 쪽 얇은 층: 실제 discord.py 객체로 바꾼 모양과 응답 방식(새 메시지/수정/입력 창)."""

from __future__ import annotations

from types import SimpleNamespace

import discord
import pytest
from discord import app_commands

from bongpal import briefing, discord_commands, panels, tasks
from bongpal.bot import DiscordPort
from bongpal.tasks import Actor
from tests.fakes import GUILD_ID, ch, flat, resolution


class Response:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def is_done(self) -> bool:
        return bool(self.calls)

    async def send_message(self, **kw) -> None:
        self.calls.append(("send", kw))

    async def edit_message(self, **kw) -> None:
        self.calls.append(("edit", kw))

    async def send_modal(self, modal) -> None:
        self.calls.append(("modal", {"modal": modal}))


@pytest.fixture
def client(db):
    res = resolution([ch("out", "briefing"), ch("pub", "잡담")], member_role="운영진")
    return SimpleNamespace(
        conn=db, guild_id=GUILD_ID, resolution=res, settings=SimpleNamespace(tz="Asia/Seoul")
    )


async def click(client, custom_id, *, ephemeral=False, roles=("r-member",), user="u-alice", **data):
    modal = "components" in data
    interaction = SimpleNamespace(
        type=discord.InteractionType.modal_submit if modal else discord.InteractionType.component,
        data={"custom_id": custom_id, **data},
        user=SimpleNamespace(id=user, roles=[SimpleNamespace(id=r) for r in roles]),
        guild_id=GUILD_ID,
        message=SimpleNamespace(flags=SimpleNamespace(ephemeral=ephemeral)),
        response=Response(),
    )
    handled = await discord_commands.handle_interaction(client, interaction)
    return handled, interaction.response.calls


async def test_briefing_click_answers_privately_and_private_click_edits(client, db, now) -> None:
    tasks.create_task(
        db, title="포스터", assignees=[("u-alice", "가나다")], actor=Actor.ai(), now=now
    )
    handled, [(how, kw)] = await click(client, "bongpal:brief:all")
    assert handled and how == "send" and kw["ephemeral"]
    assert kw["allowed_mentions"].everyone is False
    # 모두가 보는 메시지라면 어떤 버튼도 그 메시지를 바꾸지 않는다.
    _, [(how, kw)] = await click(client, "bongpal:list:all:0")
    assert how == "send" and kw["ephemeral"]
    _, [(how, kw)] = await click(client, "bongpal:open:all:0", ephemeral=True, values=["1"])
    assert how == "edit" and "포스터" in kw["embeds"][0].title
    # 미리보기에서 누른 브리핑 버튼은 미리보기를 지우지 않는다.
    _, [(how, _)] = await click(client, "bongpal:brief:my", ephemeral=True)
    assert how == "send"


async def test_errors_do_not_replace_the_screen(client, db, now) -> None:
    tasks.create_task(db, title="남의 일", actor=Actor.ai(), now=now)
    _, [(how, kw)] = await click(client, "bongpal:finish:0", ephemeral=True, values=["1"])
    assert how == "send" and kw["ephemeral"] and "담당자나 관리자만" in kw["content"]
    _, [(how, kw)] = await click(client, "bongpal:brief:all", roles=())
    assert how == "send" and "학생회 구성원만" in kw["content"] and "embeds" not in kw
    _, [(_, kw)] = await click(client, "bongpal:old:button")
    assert "더는 쓰지 않는" in kw["content"]
    assert await click(client, "other:button") == (False, [])
    client.resolution = None
    _, [(_, kw)] = await click(client, "bongpal:brief:all")
    assert "준비 중" in kw["content"]


async def test_add_modal_round_trip(client, db) -> None:
    _, [(how, kw)] = await click(client, "bongpal:brief:add")
    modal = kw["modal"]
    assert how == "modal" and modal.is_finished()
    payload = modal.to_dict()
    assert payload["custom_id"] == "bongpal:new"
    boxes = [c["component"] for c in payload["components"]]
    assert [b["custom_id"] for b in boxes] == ["title", "due"]
    submitted = [
        {"type": 18, "component": {"type": 4, "custom_id": "title", "value": "현수막"}},
        {"type": 1, "components": [{"type": 4, "custom_id": "due", "value": ""}]},
    ]
    _, [(how, kw)] = await click(client, "bongpal:new", components=submitted)
    assert how == "send" and kw["ephemeral"]
    assert [t.title for t in tasks.list_tasks(db)] == ["현수막"]


async def test_view_payload_matches_rows_and_is_not_kept_in_memory(db, now) -> None:
    for i in range(12):
        tasks.create_task(db, title=f"업무{i}", actor=Actor.ai(), now=now)
    actor = Actor("user", "u", is_admin=True, is_member=True)
    c = panels.Ctx(db, GUILD_ID, actor, now, "Asia/Seoul")
    view = discord_commands.build_view(panels.task_list(c, "all").rows)
    assert view.is_finished()  # 끝난 View는 discord.py가 저장하지 않는다
    select, buttons = view.to_components()
    assert len(select["components"][0]["options"]) == 10
    assert [b["label"] for b in buttons["components"]] == ["이전", "다음"]


async def test_post_sends_embeds_without_mentions_and_reads_markers_back(db, now) -> None:
    message = briefing.build(
        "morning", db, GUILD_ID, now, "Asia/Seoul", briefing.marker("2026-12-01:morning")
    ).message
    sent: list[dict] = []

    class Channel:
        async def send(self, **kw) -> None:
            sent.append(kw)

        async def history(self, limit):
            for author, kw in ((1, sent[0]), (2, {"content": "남의 글", "embeds": []})):
                yield SimpleNamespace(
                    author=SimpleNamespace(id=author), content=kw["content"], embeds=kw["embeds"]
                )

    bot = SimpleNamespace(get_channel=lambda _: Channel(), user=SimpleNamespace(id=1))
    port = DiscordPort(bot)
    await port.post("5", message)
    assert sent[0]["allowed_mentions"].everyone is False
    assert "suppress_embeds" not in sent[0] and sent[0]["embeds"] == message.embeds
    recent = await port.recent_bot_messages("5", 50)
    assert len(recent) == 1 and briefing.is_posted(recent, "2026-12-01:morning")
    assert "없어요" in flat(message)


async def test_commands_register_with_preview(client) -> None:
    bot = discord.Client(intents=discord.Intents.none())
    tree = app_commands.CommandTree(bot)
    discord_commands.register(client, tree)
    names = {c.name for c in tree.get_commands()}
    assert names == {
        "todo",
        "mytodo",
        "today",
        "task",
        "sync",
        "review",
        "status",
        "channel",
        "preview",
    }
    for command in tree.get_commands():
        command.to_dict(tree)
