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
GRAY = 0x95A5A6

MAX_OPTIONS = 25  # 선택 메뉴 하나에 넣을 수 있는 항목 수(Discord 제한)


@dataclass
class Button:
    label: str
    custom_id: str
    style: str = "secondary"  # primary | secondary | success | danger
    disabled: bool = False


@dataclass
class Option:
    label: str
    value: str
    description: str | None = None


@dataclass
class Select:
    custom_id: str
    placeholder: str
    options: list[Option]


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


@dataclass
class Reply:
    """응답 하나. 브리핑 게시에도 같은 모양을 쓴다."""

    text: str = ""
    embeds: list[discord.Embed] = field(default_factory=list)
    rows: list[list[Button] | Select] = field(default_factory=list)
    modal: Modal | None = None
    # True면 버튼이 달린 메시지가 본인에게만 보이는 메시지일 때 그 자리에서 바꾼다.
    # 모두가 보는 브리핑은 절대 바꾸지 않는다.
    edit: bool = False
