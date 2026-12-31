import pytest

from bongpal.config import load_settings

REQUIRED_ENV = {
    "DISCORD_BOT_TOKEN": "fake-token",
    "SERVER": "가짜 서버",
    "MEMBER_ROLE": "everyone",
    "ADMIN_ROLES": "관리팀, 부관리팀",
    "OUTPUT_CHANNEL": "todo",
}


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(REQUIRED_ENV) + [
        "EXCLUDED_CHANNELS",
        "TZ",
        "AI_PROVIDER",
        "DB_PATH",
    ]:
        monkeypatch.delenv(name, raising=False)


def test_load_settings_succeeds_with_all_required_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    for name, value in REQUIRED_ENV.items():
        monkeypatch.setenv(name, value)

    settings = load_settings()

    assert settings.discord_bot_token.get_secret_value() == "fake-token"
    assert "fake-token" not in repr(settings)
    assert settings.member_role == "everyone"
    assert settings.admin_role_names == ["관리팀", "부관리팀"]
    assert settings.output_channel == "todo"
    assert settings.excluded_channel_names == []
    assert settings.ai_provider == "mock"


def test_excluded_channels_optional_and_splits_names(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    for name, value in REQUIRED_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("EXCLUDED_CHANNELS", "관리팀, 동아리방 채팅")

    settings = load_settings()

    assert settings.excluded_channel_names == ["관리팀", "동아리방 채팅"]


def test_missing_required_vars_exits_and_does_not_leak_values(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clear_env(monkeypatch)
    secret_value = "super-secret-token-value"
    monkeypatch.setenv("DISCORD_BOT_TOKEN", secret_value)
    # 나머지 필수 변수는 비워 둔다.

    with pytest.raises(SystemExit) as exc_info:
        load_settings()

    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert "SERVER" in err
    assert "MEMBER_ROLE" in err
    assert "ADMIN_ROLES" in err
    assert "OUTPUT_CHANNEL" in err
    assert secret_value not in err
