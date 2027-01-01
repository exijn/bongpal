"""메시지 모양을 나타내는 값 객체.

버튼과 선택 메뉴는 콜백 없이 `custom_id`만 갖는다. 눌렀을 때 할 일은 `panels.handle`이 custom_id로
정하므로 봇이 재시작해도, 예전 메시지에서도 그대로 동작한다. Discord 객체로 바꾸는 일은
`discord_commands`가 한다.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import discord

RED = 0xED4245
GREEN = 0x57F287
BLUE = 0x3498DB
YELLOW = 0xFEE75C
GRAY = 0x95A5A6

MAX_OPTIONS = 25  # 선택 메뉴 하나에 넣을 수 있는 항목 수(Discord 제한)


@dataclass
class Button:
    label: str
    custom_id: str = ""
    style: str = "secondary"  # primary | secondary | success | danger
    disabled: bool = False
    url: str | None = None  # 있으면 링크 버튼(custom_id 없음)


@dataclass
class Option:
    label: str
    value: str
    description: str | None = None
    default: bool = False


@dataclass
class Select:
    custom_id: str
    placeholder: str
    options: list[Option]


@dataclass
class UserSelect:
    """사람을 고르는 메뉴. 모두 지우면 빈 값으로 온다."""

    custom_id: str
    placeholder: str
    user_ids: list[str]  # 지금 골라져 있는 사람
    max_values: int = 10


@dataclass
class Input:
    custom_id: str
    label: str
    value: str = ""
    placeholder: str = ""
    required: bool = False
    max_length: int = 100


@dataclass
class Modal:
    title: str
    custom_id: str
    inputs: list[Input]


Row = list[Button] | Select | UserSelect


@dataclass
class Reply:
    """메시지 하나의 모양. 채널에 올리는 카드에도 명령 응답에도 쓴다."""

    text: str = ""
    embeds: list[discord.Embed] = field(default_factory=list)
    rows: list[Row] = field(default_factory=list)
    modal: Modal | None = None
    # True면 버튼이 달린 메시지가 본인에게만 보이는 메시지일 때 그 자리에서 바꾼다.
    # 모두가 보는 카드와 목록은 Board만 고친다.
    edit: bool = False
    # True면 눌린 것을 받았다고만 답한다. 바뀐 모양은 Board가 카드에 반영한다.
    quiet: bool = False
