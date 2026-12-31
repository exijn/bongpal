"""환경변수 기반 설정 로딩.

필수 변수가 없으면 변수 이름만 알리고 종료한다.
값은 어떤 경우에도 로그나 예외 메시지에 남기지 않는다.

Discord 쪽 설정(`server`, `member_role`, `admin_roles`, `output_channel`,
`excluded_channels`)은 숫자 ID가 아니라 이름이다. 이름 -> ID 해석은 Discord API 접근이
필요하므로 이 모듈이 아니라 길드에 연결하는 쪽(`bongpal.discord`)에서 한다.
"""

from __future__ import annotations

import sys

from pydantic import SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict


def _split_names(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    discord_bot_token: SecretStr  # repr이나 로그에 값이 나오지 않는다
    server: str
    member_role: str
    admin_roles: str
    output_channel: str
    excluded_channels: str = ""

    tz: str = "Asia/Seoul"
    morning_briefing_time: str = "07:30"
    evening_briefing_time: str = "21:30"
    initial_backfill_days: int = 14
    message_retention_days: int = 30
    rescan_days: int = 7
    ai_provider: str = "mock"
    ai_timeout_seconds: int = 300
    ai_max_calls_per_day: int = 10
    # Codex CLI 실행 명령(셸 없이 공백으로 나눔). 운영 이미지는 별도 사용자로 실행하도록
    # compose.yaml에서 `sudo -n -H -u bongpal-ai /usr/local/bin/bongpal-codex {timeout}`로 지정한다.
    codex_command: str = "codex"
    codex_home: str = ""  # 비우면 Codex 기본값(실행 사용자의 ~/.codex)
    codex_model: str = ""

    db_path: str = "/data/bongpal.db"

    @property
    def admin_role_names(self) -> list[str]:
        return _split_names(self.admin_roles)

    @property
    def excluded_channel_names(self) -> list[str]:
        return _split_names(self.excluded_channels)


REQUIRED_FIELDS = {
    "discord_bot_token": "DISCORD_BOT_TOKEN",
    "server": "SERVER",
    "member_role": "MEMBER_ROLE",
    "admin_roles": "ADMIN_ROLES",
    "output_channel": "OUTPUT_CHANNEL",
}


def load_settings() -> Settings:
    try:
        return Settings()  # type: ignore[call-arg]
    except ValidationError as exc:
        names = []
        for error in exc.errors():
            field = str(error["loc"][0])
            env_name = REQUIRED_FIELDS.get(field, field.upper())
            names.append(env_name)
        for env_name in sorted(set(names)):
            print(f"필수 환경변수 누락 또는 형식 오류: {env_name}", file=sys.stderr)
        sys.exit(1)
