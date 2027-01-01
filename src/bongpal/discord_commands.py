"""슬래시 명령 등록과 상호작용 처리(Discord 쪽 얇은 층).

로직은 `bongpal.commands`와 `bongpal.panels`에 있다. 버튼, 선택 메뉴, 입력 창은 View 콜백 대신
`on_interaction`에서 custom_id로 처리하므로 봇이 재시작해도 예전 메시지의 버튼이 그대로 동작한다.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

import discord
from discord import app_commands

from bongpal import commands, panels, people, ui
from bongpal.items import Actor, ItemError, PermissionDenied
from bongpal.timeutil import utcnow
from bongpal.ui import Reply

if TYPE_CHECKING:
    from bongpal.bot import BongpalClient

logger = logging.getLogger("bongpal.commands")
NO_MENTIONS = discord.AllowedMentions.none()

KIND_CHOICES = [
    app_commands.Choice(name="목록", value="index"),
    app_commands.Choice(name="카드", value="cards"),
    app_commands.Choice(name="내일 아침 알림", value="reminder"),
]


def _actor(client: BongpalClient, interaction: discord.Interaction) -> Actor | None:
    roles = getattr(interaction.user, "roles", None) or []
    role_ids = {str(r.id) for r in roles}
    guild_id = str(interaction.guild_id) if interaction.guild_id else None
    return commands.actor_for(str(interaction.user.id), role_ids, client.resolution, guild_id)


STYLES = {
    "primary": discord.ButtonStyle.primary,
    "secondary": discord.ButtonStyle.secondary,
    "success": discord.ButtonStyle.success,
    "danger": discord.ButtonStyle.danger,
}


def build_view(rows: list) -> discord.ui.View:
    """버튼 줄을 Discord View로 바꾼다.

    처리는 custom_id로 하므로 View를 끝난 상태로 만들어 discord.py가 메모리에 쌓아 두지 않게 한다.
    """
    view = discord.ui.View(timeout=None)
    for index, row in enumerate(rows):
        if isinstance(row, ui.UserSelect):
            view.add_item(
                discord.ui.UserSelect(
                    custom_id=row.custom_id,
                    placeholder=row.placeholder,
                    min_values=0,
                    max_values=row.max_values,
                    default_values=[
                        discord.SelectDefaultValue(
                            id=int(uid), type=discord.SelectDefaultValueType.user
                        )
                        for uid in row.user_ids
                    ],
                    row=index,
                )
            )
            continue
        if isinstance(row, ui.Select):
            options = [
                discord.SelectOption(
                    label=o.label, value=o.value, description=o.description, default=o.default
                )
                for o in row.options
            ]
            view.add_item(
                discord.ui.Select(
                    custom_id=row.custom_id,
                    placeholder=row.placeholder,
                    options=options,
                    row=index,
                )
            )
            continue
        for b in row:
            view.add_item(
                discord.ui.Button(
                    label=b.label,
                    custom_id=None if b.url else b.custom_id,
                    url=b.url,
                    style=discord.ButtonStyle.link if b.url else STYLES[b.style],
                    disabled=b.disabled,
                    row=index,
                )
            )
    view.stop()
    return view


def build_modal(spec: ui.Modal) -> discord.ui.Modal:
    modal = discord.ui.Modal(title=spec.title, custom_id=spec.custom_id, timeout=None)
    for i in spec.inputs:
        box = discord.ui.TextInput(
            custom_id=i.custom_id,
            default=i.value or None,
            placeholder=i.placeholder or None,
            required=i.required,
            max_length=i.max_length,
        )
        modal.add_item(discord.ui.Label(text=i.label, component=box))
    modal.stop()
    return modal


def message_kwargs(reply: Reply) -> dict:
    """새 메시지로 보낼 때의 인자. 카드와 명령 응답이 함께 쓴다."""
    kwargs: dict = {"allowed_mentions": NO_MENTIONS}
    if reply.text:
        kwargs["content"] = reply.text
    if reply.embeds:
        kwargs["embeds"] = reply.embeds
    if reply.rows:
        kwargs["view"] = build_view(reply.rows)
    return kwargs


def _on_private_message(interaction: discord.Interaction) -> bool:
    message = interaction.message
    return message is not None and message.flags.ephemeral


async def _send(interaction: discord.Interaction, reply: Reply) -> None:
    if reply.modal is not None:
        await interaction.response.send_modal(build_modal(reply.modal))
    elif reply.quiet:
        await interaction.response.defer()
    elif interaction.response.is_done():
        await interaction.followup.send(ephemeral=True, **message_kwargs(reply))
    elif reply.edit and _on_private_message(interaction):
        await interaction.response.edit_message(
            content=reply.text or None,
            embeds=reply.embeds,
            view=build_view(reply.rows) if reply.rows else None,
            allowed_mentions=NO_MENTIONS,
        )
    else:
        await interaction.response.send_message(ephemeral=True, **message_kwargs(reply))


def _selected_people(client: BongpalClient, data: dict) -> dict[str, tuple[str, bool]]:
    """담당자 메뉴에서 고른 사람의 닉네임과 학생회 여부. 봇은 학생회가 아닌 것으로 본다."""
    resolved = data.get("resolved") or {}
    found = {}
    for uid, member in (resolved.get("members") or {}).items():
        user = (resolved.get("users") or {}).get(uid) or {}
        name = member.get("nick") or user.get("global_name") or user.get("username") or ""
        roles = {str(r) for r in member.get("roles") or []}
        council = not user.get("bot") and people.is_council(roles, client.resolution)
        if council:
            people.upsert_member(client.conn, uid, name, sorted(roles), utcnow())
        found[uid] = (name, council)
    return found


def _ctx(client: BongpalClient, actor: Actor, chosen: dict | None = None) -> panels.Ctx:
    return panels.Ctx(
        client.conn,
        client.guild_id or "",
        client.resolution.output_channel_id or "",
        actor,
        utcnow(),
        client.settings.tz,
        people=chosen or {},
    )


def _refresh_cards(client: BongpalClient, touched: set[int]) -> None:
    if touched and client.card_handler is not None:
        client.card_handler(touched)


async def run_command(
    client: BongpalClient,
    interaction: discord.Interaction,
    name: str,
    handler: Callable[[Actor], Reply | Awaitable[Reply]],
) -> None:
    try:
        if client.resolution is None:
            raise ItemError("아직 준비 중이에요. 잠시 뒤 다시 해 주세요.")
        actor = _actor(client, interaction)
        commands.check_access(actor, name)
        assert actor is not None
        # 변경 기록에 이름이 나오도록 누른 사람의 닉네임과 역할을 맞춰 둔다.
        user = interaction.user
        role_ids = [str(r.id) for r in user.roles]
        people.upsert_member(client.conn, actor.id, user.display_name, role_ids, utcnow())
        result = handler(actor)
        reply = await result if isinstance(result, Awaitable) else result
    except (PermissionDenied, ItemError) as exc:
        reply = Reply(str(exc))
    except Exception:
        logger.exception("명령 처리 실패: %s", name)
        reply = Reply("처리하는 중에 문제가 생겼어요. 잠시 뒤 다시 해 주세요.")
    await _send(interaction, reply)


def register(client: BongpalClient, tree: app_commands.CommandTree) -> None:
    conn = client.conn

    def ctx(actor: Actor) -> panels.Ctx:
        return _ctx(client, actor)

    @tree.command(name="list", description="남은 일정을 모두 봅니다")
    async def list_all(interaction: discord.Interaction) -> None:
        await run_command(client, interaction, "list", lambda a: panels.item_list(ctx(a), "all"))

    @tree.command(name="my", description="내가 맡은 일정을 봅니다")
    async def my(interaction: discord.Interaction) -> None:
        await run_command(client, interaction, "my", lambda a: panels.item_list(ctx(a), "my"))

    @tree.command(name="log", description="최근 변경을 보고 빠진 일정을 되살립니다 (관리자)")
    async def log(interaction: discord.Interaction) -> None:
        await run_command(client, interaction, "log", lambda a: panels.log(ctx(a)))

    @tree.command(name="sync", description="지금 수집과 분석을 실행합니다")
    async def sync(interaction: discord.Interaction) -> None:
        async def handler(actor: Actor) -> Reply:
            if client.sync_handler is None:
                return Reply("아직 준비 중이에요.")
            await interaction.response.defer(ephemeral=True, thinking=True)
            return await client.sync_handler()

        await run_command(client, interaction, "sync", handler)

    @tree.command(name="review", description="AI 제안을 검토합니다 (관리자)")
    async def review(interaction: discord.Interaction) -> None:
        await run_command(client, interaction, "review", lambda a: panels.review(ctx(a)))

    @tree.command(name="status", description="실행 이력과 오류를 봅니다 (관리자)")
    async def status(interaction: discord.Interaction) -> None:
        await run_command(
            client,
            interaction,
            "status",
            lambda a: panels.status(ctx(a), client.resolution),
        )

    @tree.command(name="preview", description="채널에 올라갈 모양을 나에게만 보여 줍니다 (관리자)")
    @app_commands.describe(kind="볼 것")
    @app_commands.choices(kind=KIND_CHOICES)
    async def preview(interaction: discord.Interaction, kind: app_commands.Choice[str]) -> None:
        await run_command(
            client, interaction, "preview", lambda a: panels.preview(ctx(a), kind.value)
        )

    channel_group = app_commands.Group(name="channel", description="수집 제외 채널 관리 (관리자)")

    @channel_group.command(name="exclude", description="채널/카테고리를 수집에서 제외합니다")
    async def channel_exclude(interaction: discord.Interaction, name: str) -> None:
        async def handler(actor: Actor) -> Reply:
            reply, changed = commands.channel_exclude(
                conn, actor, utcnow(), client.resolution, name
            )
            if changed:
                await client.refresh_resolution()
            return reply

        await run_command(client, interaction, "channel", handler)

    @channel_group.command(name="include", description="제외 목록에서 뺍니다")
    async def channel_include(interaction: discord.Interaction, name: str) -> None:
        async def handler(actor: Actor) -> Reply:
            reply, changed = commands.channel_include(conn, actor, name)
            if changed:
                await client.refresh_resolution()
            return reply

        await run_command(client, interaction, "channel", handler)

    @channel_group.command(name="list", description="제외 목록과 사유를 봅니다")
    async def channel_list(interaction: discord.Interaction) -> None:
        await run_command(
            client,
            interaction,
            "channel",
            lambda a: commands.channel_list(conn, a, client.resolution),
        )

    tree.add_command(channel_group)

    department_group = app_commands.Group(name="department", description="부서 관리 (관리자)")

    async def department(interaction: discord.Interaction, change) -> None:
        def handler(actor: Actor) -> Reply:
            reply, touched = change(actor)
            _refresh_cards(client, touched)
            return reply

        await run_command(client, interaction, "department", handler)

    @department_group.command(name="list", description="부서와 연결된 채널을 봅니다")
    async def department_list(interaction: discord.Interaction) -> None:
        await run_command(
            client,
            interaction,
            "department",
            lambda a: commands.department_list(conn, a, client.resolution),
        )

    @department_group.command(name="add", description="역할을 부서로 등록합니다")
    async def department_add(interaction: discord.Interaction, role: discord.Role) -> None:
        await department(
            interaction,
            lambda a: commands.department_role(
                conn, a, utcnow(), client.resolution, str(role.id), True
            ),
        )

    @department_group.command(name="remove", description="역할을 부서 목록에서 뺍니다")
    async def department_remove(interaction: discord.Interaction, role: discord.Role) -> None:
        await department(
            interaction,
            lambda a: commands.department_role(
                conn, a, utcnow(), client.resolution, str(role.id), False
            ),
        )

    @department_group.command(name="channel", description="채널의 부서를 정합니다")
    @app_commands.describe(role="비우면 부서 없는 채널로 둡니다")
    async def department_channel(
        interaction: discord.Interaction,
        channel: discord.TextChannel | discord.ForumChannel,
        role: discord.Role | None = None,
    ) -> None:
        await department(
            interaction,
            lambda a: commands.department_channel(
                conn,
                a,
                utcnow(),
                (str(channel.id), channel.name),
                str(role.id) if role else None,
            ),
        )

    tree.add_command(department_group)


def submitted_fields(components: list) -> dict[str, str]:
    """입력 창에서 낸 값. 줄(Action Row)이나 라벨(Label) 안에 들어 있는 입력을 모두 찾는다."""
    out: dict[str, str] = {}
    for c in components:
        if "custom_id" in c and "value" in c:
            out[c["custom_id"]] = c["value"] or ""
        inner = c.get("components") or ([c["component"]] if c.get("component") else [])
        out.update(submitted_fields(inner))
    return out


async def handle_interaction(client: BongpalClient, interaction: discord.Interaction) -> bool:
    """버튼, 선택 메뉴, 입력 창이면 처리하고 True. 누를 때마다 권한을 확인한다."""
    if interaction.type not in (
        discord.InteractionType.component,
        discord.InteractionType.modal_submit,
    ):
        return False
    data = interaction.data or {}
    custom_id = data.get("custom_id", "")
    if not custom_id.startswith(panels.PREFIX + ":"):
        return False

    touched: set[int] = set()

    def handler(actor: Actor) -> Reply:
        ctx = _ctx(client, actor, _selected_people(client, data))
        ctx.touched = touched
        values = list(data.get("values") or [])
        fields = submitted_fields(data.get("components") or [])
        reply = panels.handle(ctx, custom_id, values, fields)
        return reply or Reply("더는 쓰지 않는 버튼이에요. 명령어로 다시 열어 주세요.")

    # 관리자 전용인 것은 panels가 다시 확인한다.
    try:
        await run_command(client, interaction, "button", handler)
    finally:
        # 응답이 늦거나 실패해도 DB는 이미 바뀌었으므로 카드는 고친다.
        _refresh_cards(client, touched)
    return True
