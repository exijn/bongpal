"""Discord 쪽 얇은 층: 실제 discord.py 객체로 바꾼 모양과 응답 방식(새 메시지/수정/입력 창)."""

from __future__ import annotations

from types import SimpleNamespace

import discord
import pytest
from discord import app_commands

from bongpal import cards, discord_commands, items, main, people
from bongpal.bot import DiscordPort, build_intents
from bongpal.items import Actor
from tests.fakes import GUILD_ID, ch, resolution


class Response:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def is_done(self) -> bool:
        return bool(self.calls)

    async def send_message(self, **kw) -> None:
        self.calls.append(("send", kw))

    async def edit_message(self, **kw) -> None:
        self.calls.append(("edit", kw))

    async def defer(self) -> None:
        self.calls.append(("defer", {}))

    async def send_modal(self, modal) -> None:
        self.calls.append(("modal", {"modal": modal}))


@pytest.fixture
def client(db):
    res = resolution([ch("out", "briefing"), ch("pub", "잡담")], member_role="운영진")
    touched: list[set[int]] = []
    return SimpleNamespace(
        conn=db,
        guild_id=GUILD_ID,
        resolution=res,
        settings=SimpleNamespace(tz="Asia/Seoul"),
        card_handler=touched.append,
        touched=touched,
    )


async def click(client, custom_id, *, ephemeral=False, roles=("r-member",), user="11", **data):
    modal = "components" in data
    interaction = SimpleNamespace(
        type=discord.InteractionType.modal_submit if modal else discord.InteractionType.component,
        data={"custom_id": custom_id, **data},
        user=SimpleNamespace(
            id=user, display_name="1101 이도윤", roles=[SimpleNamespace(id=r) for r in roles]
        ),
        guild_id=GUILD_ID,
        message=SimpleNamespace(flags=SimpleNamespace(ephemeral=ephemeral)),
        response=Response(),
    )
    handled = await discord_commands.handle_interaction(client, interaction)
    return handled, interaction.response.calls


def _item(db, now, **kw) -> int:
    return items.create(db, title="포스터", actor=Actor.ai(), now=now, **kw)


async def test_card_clicks_never_edit_the_public_message(client, db, now) -> None:
    i = _item(db, now)
    _, [(how, _)] = await click(client, f"bongpal:status:{i}", values=["DOING"])
    assert how == "defer" and client.touched == [{i}]  # 카드는 Board가 고친다
    assert people.members(db) == {"11": "1101 이도윤"}  # 변경 기록에 나올 이름
    handled, [(how, kw)] = await click(client, f"bongpal:edit:{i}")
    assert handled and how == "send" and kw["ephemeral"]
    assert kw["allowed_mentions"].everyone is False and kw["allowed_mentions"].users is False
    who = kw["view"].children[0]
    _, [(how, _)] = await click(client, who.custom_id, values=["11"])
    assert how == "send"  # 모두가 보는 메시지라면 어떤 버튼도 그 메시지를 바꾸지 않는다
    _, [(how, kw)] = await click(client, "bongpal:open", ephemeral=True, values=[str(i)])
    assert how == "edit" and "포스터" in kw["embeds"][0].title


async def test_user_select_checks_council_role(client, db, now) -> None:
    i = _item(db, now)
    base = items.last_log_id(db, i)

    def resolved(uid, roles, bot=False):
        return {
            "members": {uid: {"nick": "1102 박하린", "roles": roles}},
            "users": {uid: {"username": "x", "bot": bot}},
        }

    for roles, bot in (([], False), (["r-member"], True)):
        await click(
            client, f"bongpal:who:{i}:{base}", values=["22"], resolved=resolved("22", roles, bot)
        )
        assert items.get(db, i).assignees == []
    await click(
        client, f"bongpal:who:{i}:{base}", values=["22"], resolved=resolved("22", ["r-member"])
    )
    assert items.get(db, i).assignees == [("22", "1102 박하린")]


async def test_permission_is_checked_on_every_click(client, db, now) -> None:
    i = _item(db, now)
    _, [(how, kw)] = await click(client, f"bongpal:status:{i}", roles=(), values=["DONE"])
    assert how == "send" and "학생회 구성원만" in kw["content"] and "embeds" not in kw
    assert items.get(db, i).status == "TODO" and client.touched == []
    _, [(_, kw)] = await click(client, f"bongpal:restore:{i}:0")
    assert "관리자만" in kw["content"]
    _, [(_, kw)] = await click(client, "bongpal:brief:all")  # 예전 브리핑의 버튼
    assert "더는 쓰지 않는" in kw["content"]
    assert await click(client, "other:button") == (False, [])
    client.resolution = None
    _, [(_, kw)] = await click(client, f"bongpal:edit:{i}")
    assert "준비 중" in kw["content"]


async def test_add_modal_round_trip(client, db) -> None:
    _, [(how, kw)] = await click(client, "bongpal:add")
    modal = kw["modal"]
    assert how == "modal" and modal.is_finished()
    payload = modal.to_dict()
    boxes = [c["component"] for c in payload["components"]]
    assert payload["custom_id"] == "bongpal:new"
    assert [b["custom_id"] for b in boxes] == ["title", "when"]
    submitted = [
        {"type": 18, "component": {"type": 4, "custom_id": "title", "value": "현수막"}},
        {"type": 1, "components": [{"type": 4, "custom_id": "when", "value": ""}]},
    ]
    _, [(how, kw)] = await click(client, "bongpal:new", components=submitted)
    assert how == "send" and kw["ephemeral"]
    assert [i.title for i in items.list_items(db)] == ["현수막"]


async def test_card_view_payload(db, now) -> None:
    db.execute(
        "INSERT INTO messages (id, source_id, top_channel_id, author_id, author_name, content,"
        " created_at) VALUES ('7', 'pub', 'pub', '1', 'n', 'c', 'x')"
    )
    db.execute(
        "INSERT INTO sources (id, top_channel_id, kind, name, state, updated_at)"
        " VALUES ('pub', 'pub', 'text', '잡담', 'ACTIVE', 'x')"
    )
    i = _item(db, now, source_message_ids=["7"])
    v = cards.View(db, GUILD_ID, "out", now, "Asia/Seoul")
    view = discord_commands.build_view(cards.card(v, items.get(db, i)).rows)
    assert view.is_finished()  # 끝난 View는 discord.py가 저장하지 않는다
    select, buttons = view.to_components()
    assert [o["default"] for o in select["components"][0]["options"]] == [True, False, False]
    link = buttons["components"][2]
    assert link["url"].endswith("/pub/7") and "custom_id" not in link


async def test_port_sends_edits_deletes_and_reads_back(db, now) -> None:
    i = _item(db, now)
    v = cards.View(db, GUILD_ID, "out", now, "Asia/Seoul")
    reply = cards.card(v, items.get(db, i))
    calls: list[tuple[str, dict]] = []
    response = SimpleNamespace(status=404, reason="x")

    class Message:
        def __init__(self, mid) -> None:
            self.mid = mid

        async def edit(self, **kw) -> None:
            if self.mid == 404:
                raise discord.NotFound(response, "gone")
            calls.append(("edit", kw))

        async def delete(self) -> None:
            raise discord.NotFound(response, "gone")

    class Channel:
        get_partial_message = Message

        async def send(self, **kw):
            calls.append(("send", kw))
            return SimpleNamespace(id=5)

        async def history(self, limit):
            assert limit is None
            row = SimpleNamespace(children=[SimpleNamespace(custom_id=f"bongpal:status:{i}")])
            for author in (1, 2):
                yield SimpleNamespace(
                    id=5,
                    author=SimpleNamespace(id=author),
                    content="",
                    embeds=reply.embeds,
                    components=[row],
                )

    port = DiscordPort(SimpleNamespace(get_channel=lambda _: Channel(), user=SimpleNamespace(id=1)))
    assert await port.send("9", reply) == "5"
    assert await port.edit("9", "5", reply) and not await port.edit("9", "404", reply)
    await port.delete("9", "404")  # 이미 지워졌으면 조용히 넘어간다
    assert [how for how, _ in calls] == ["send", "edit"]
    assert all(kw["allowed_mentions"].everyone is False for _, kw in calls)
    assert calls[1][1]["content"] is None
    [mine] = await port.own_messages("9")
    assert cards.identify(mine) == ("card", i)


async def test_commands_register(client) -> None:
    bot = discord.Client(intents=discord.Intents.none())
    tree = app_commands.CommandTree(bot)
    discord_commands.register(client, tree)
    assert {c.name for c in tree.get_commands()} == {
        "list",
        "my",
        "log",
        "sync",
        "review",
        "status",
        "channel",
        "department",
        "preview",
    }
    for command in tree.get_commands():
        command.to_dict(tree)


def test_members_intent_rejection_logs_and_reconnects_without_it(monkeypatch, caplog) -> None:
    assert build_intents().members and not build_intents(False).members
    tried = []

    def run(settings, conn, provider, *, members_intent) -> None:
        tried.append(members_intent)
        if members_intent:
            raise discord.PrivilegedIntentsRequired(None)

    settings = SimpleNamespace(db_path=":memory:", ai_provider="mock")
    monkeypatch.setattr(main, "load_settings", lambda: settings)
    monkeypatch.setattr(main, "run", run)
    main.main()
    assert tried == [True, False] and "Server Members Intent" in caplog.text
