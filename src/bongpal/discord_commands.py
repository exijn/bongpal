"""슬래시 명령 등록과 상호작용 처리(Discord 쪽 얇은 층).

로직은 `bongpal.commands`에 있다. 검토 버튼은 View 콜백 대신 `on_interaction`에서
custom_id로 처리하므로 봇이 재시작해도 예전 메시지의 버튼이 그대로 동작한다.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

import discord
from discord import app_commands

from bongpal import commands
from bongpal.commands import Reply
from bongpal.tasks import Actor, PermissionDenied, TaskError
from bongpal.timeutil import utcnow

if TYPE_CHECKING:
    from bongpal.bot import BongpalClient

logger = logging.getLogger("bongpal.commands")
NO_MENTIONS = discord.AllowedMentions.none()

STATUS_CHOICES = [
    app_commands.Choice(name="대기", value="PENDING"),
    app_commands.Choice(name="진행 중", value="IN_PROGRESS"),
    app_commands.Choice(name="막힘", value="BLOCKED"),
    app_commands.Choice(name="완료", value="COMPLETED"),
    app_commands.Choice(name="취소", value="CANCELLED"),
]


def _actor(client: BongpalClient, interaction: discord.Interaction) -> Actor | None:
    roles = getattr(interaction.user, "roles", None) or []
    role_ids = {str(r.id) for r in roles}
    guild_id = str(interaction.guild_id) if interaction.guild_id else None
    return commands.actor_for(str(interaction.user.id), role_ids, client.resolution, guild_id)


def _review_view(reply: Reply) -> discord.ui.View | None:
    if not reply.review_items:
        return None
    view = discord.ui.View(timeout=None)
    for row, (pid, label) in enumerate(reply.review_items):
        view.add_item(
            discord.ui.Button(
                label=f"승인 {label}",
                style=discord.ButtonStyle.success,
                custom_id=commands.review_button_id("approve", pid),
                row=row,
            )
        )
        view.add_item(
            discord.ui.Button(
                label=f"반려 {label}",
                style=discord.ButtonStyle.danger,
                custom_id=commands.review_button_id("reject", pid),
                row=row,
            )
        )
    return view


async def _send(interaction: discord.Interaction, reply: Reply) -> None:
    kwargs = {"ephemeral": True, "allowed_mentions": NO_MENTIONS}
    view = _review_view(reply)
    if view is not None:
        kwargs["view"] = view
    if interaction.response.is_done():
        await interaction.followup.send(reply.text, **kwargs)
    else:
        await interaction.response.send_message(reply.text, **kwargs)


async def run_command(
    client: BongpalClient,
    interaction: discord.Interaction,
    name: str,
    handler: Callable[[Actor], Reply | Awaitable[Reply]],
) -> None:
    try:
        actor = _actor(client, interaction)
        commands.check_access(actor, name)
        assert actor is not None
        result = handler(actor)
        reply = await result if isinstance(result, Awaitable) else result
    except (PermissionDenied, TaskError) as exc:
        reply = Reply(str(exc))
    except Exception:
        logger.exception("명령 처리 실패: %s", name)
        reply = Reply("처리하는 중에 문제가 생겼어요. 잠시 뒤 다시 해 주세요.")
    await _send(interaction, reply)


def _member_tuple(member: discord.Member | discord.User | None) -> tuple[str, str] | None:
    if member is None:
        return None
    return str(member.id), member.display_name


def register(client: BongpalClient, tree: app_commands.CommandTree) -> None:
    conn = client.conn
    settings = client.settings

    def gid() -> str:
        return client.guild_id or ""

    @tree.command(name="todo", description="미완료 업무를 봅니다")
    async def todo(interaction: discord.Interaction) -> None:
        await run_command(
            client,
            interaction,
            "todo",
            lambda a: commands.todo(conn, gid(), utcnow(), settings.tz),
        )

    @tree.command(name="mytodo", description="내가 맡은 업무를 봅니다")
    async def mytodo(interaction: discord.Interaction) -> None:
        await run_command(
            client,
            interaction,
            "mytodo",
            lambda a: commands.mytodo(conn, gid(), a, utcnow(), settings.tz),
        )

    @tree.command(name="today", description="오늘 일정과 마감을 봅니다")
    async def today(interaction: discord.Interaction) -> None:
        await run_command(
            client,
            interaction,
            "today",
            lambda a: commands.today_view(conn, gid(), utcnow(), settings.tz),
        )

    task_group = app_commands.Group(name="task", description="업무 등록/수정/완료")

    @task_group.command(name="create", description="업무를 등록합니다")
    @app_commands.describe(title="업무 제목", due="마감일 YYYY-MM-DD", assignee="담당자")
    async def task_create(
        interaction: discord.Interaction,
        title: str,
        due: str | None = None,
        assignee: discord.Member | None = None,
    ) -> None:
        await run_command(
            client,
            interaction,
            "task",
            lambda a: commands.task_create(
                conn, a, utcnow(), title=title, due_date=due, assignee=_member_tuple(assignee)
            ),
        )

    @task_group.command(name="edit", description="업무를 고칩니다 (담당자/관리자)")
    @app_commands.describe(
        task_id="업무 번호",
        title="새 제목",
        due="새 마감일 YYYY-MM-DD",
        clear_due="마감일 지우기",
        status="상태",
        assignee="새 담당자",
        clear_assignee="담당자 지우기",
    )
    @app_commands.choices(status=STATUS_CHOICES)
    async def task_edit(
        interaction: discord.Interaction,
        task_id: int,
        title: str | None = None,
        due: str | None = None,
        clear_due: bool = False,
        status: app_commands.Choice[str] | None = None,
        assignee: discord.Member | None = None,
        clear_assignee: bool = False,
    ) -> None:
        await run_command(
            client,
            interaction,
            "task",
            lambda a: commands.task_edit(
                conn,
                a,
                utcnow(),
                task_id,
                title=title,
                due_date=due,
                clear_due=clear_due,
                status=status.value if status else None,
                assignee=_member_tuple(assignee),
                clear_assignee=clear_assignee,
            ),
        )

    @task_group.command(name="done", description="업무를 완료합니다 (담당자/관리자)")
    async def task_done(interaction: discord.Interaction, task_id: int) -> None:
        await run_command(
            client, interaction, "task", lambda a: commands.task_done(conn, a, utcnow(), task_id)
        )

    tree.add_command(task_group)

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
        await run_command(
            client, interaction, "review", lambda a: commands.review_list(conn, gid())
        )

    @tree.command(name="status", description="실행 이력과 오류를 봅니다 (관리자)")
    async def status(interaction: discord.Interaction) -> None:
        await run_command(
            client,
            interaction,
            "status",
            lambda a: commands.status_view(conn, client.resolution, utcnow(), settings.tz),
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


async def handle_component(client: BongpalClient, interaction: discord.Interaction) -> bool:
    """검토 버튼이면 처리하고 True."""
    if interaction.type != discord.InteractionType.component:
        return False
    custom_id = (interaction.data or {}).get("custom_id", "")
    parsed = commands.parse_review_button(custom_id)
    if parsed is None:
        return False
    action, pid = parsed
    await run_command(
        client,
        interaction,
        "review",
        lambda a: commands.review_decide(client.conn, a, utcnow(), action, pid),
    )
    return True
