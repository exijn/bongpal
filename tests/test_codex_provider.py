"""T7 Codex Provider 테스트. 실제 codex 대신 tests/fake_codex.py를 실행한다."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

from bongpal.ai.codex import CodexProvider, classify_failure
from bongpal.ai.provider import ProviderError, ProviderErrorKind

ROOT = Path(__file__).resolve().parent


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    script = tmp_path / "fake_codex.py"
    shutil.copy(ROOT / "fake_codex.py", script)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "fake-discord-token-must-not-leak")
    monkeypatch.setenv("SOME_OTHER_SECRET", "nope")

    def make(*modes: str, timeout: float = 20) -> CodexProvider:
        (tmp_path / "mode.json").write_text(json.dumps(list(modes)), encoding="utf-8")
        return CodexProvider(
            command=[sys.executable, str(script)],
            timeout_seconds=timeout,
            codex_home=str(tmp_path / "home" / ".codex"),
        )

    def records() -> list[dict]:
        path = tmp_path / "record.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    return make, records


async def test_success_uses_argv_stdin_schema_output_file_and_empty_workdir(fake) -> None:
    make, records = fake
    provider = make("ok")
    raw = await provider.analyze("프롬프트 본문")
    assert json.loads(raw) == {"actions": []}

    [rec] = records()
    argv = rec["argv"]
    assert argv[0] == "exec"
    for flag in (
        "--ephemeral",
        "--skip-git-repo-check",
        "--ignore-user-config",
        "--output-schema",
        "-o",
    ):
        assert flag in argv
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    assert argv[argv.index("--web-search") + 1] == "disabled"
    assert argv[-1] == "-"  # 프롬프트는 인자가 아니라 stdin으로
    assert "프롬프트 본문" not in " ".join(argv)
    assert rec["stdin"] == "프롬프트 본문"
    assert rec["cwd_entries"] == []  # 빈 임시 폴더
    assert Path(argv[argv.index("--output-schema") + 1]).name == "analysis_schema.json"
    assert not Path(rec["cwd"]).exists()  # 끝나면 지운다


async def test_environment_is_minimal_and_never_contains_discord_token(fake) -> None:
    make, records = fake
    await make("ok").analyze("p")
    env = records()[0]["env"]
    assert "DISCORD_BOT_TOKEN" not in env and "SOME_OTHER_SECRET" not in env
    assert "fake-discord-token-must-not-leak" not in json.dumps(env)
    allowed = {"PATH", "LANG", "LC_ALL", "TZ", "NO_COLOR", "CODEX_HOME", "HOME", "SYSTEMROOT"}
    # Windows는 프로세스 시작 시 몇 가지 변수를 스스로 채운다.
    windows_auto = {"COMSPEC", "PATHEXT", "SYSTEMDRIVE", "WINDIR", "PROMPT"}
    assert set(env) - allowed - (windows_auto if os.name == "nt" else set()) == set()
    assert env["CODEX_HOME"].endswith(".codex")


@pytest.mark.parametrize(
    ("mode", "kind"),
    [
        ("auth", ProviderErrorKind.AUTH),
        ("usage", ProviderErrorKind.USAGE_LIMIT),
        ("crash", ProviderErrorKind.UNAVAILABLE),
    ],
)
async def test_non_retryable_errors_are_classified_and_not_retried(fake, mode, kind) -> None:
    make, records = fake
    with pytest.raises(ProviderError) as exc_info:
        await make(mode).analyze("p")
    assert exc_info.value.kind == kind
    assert len(records()) == 1


async def test_invalid_output_is_retried_once_then_succeeds(fake) -> None:
    make, records = fake
    raw = await make("invalid", "ok").analyze("p")
    assert json.loads(raw) == {"actions": []}
    assert len(records()) == 2


async def test_invalid_output_twice_fails_as_invalid_output(fake) -> None:
    make, records = fake
    with pytest.raises(ProviderError) as exc_info:
        await make("invalid", "no_output").analyze("p")
    assert exc_info.value.kind == ProviderErrorKind.INVALID_OUTPUT
    assert len(records()) == 2


async def test_timeout_kills_process_and_is_classified(fake) -> None:
    make, records = fake
    provider = make("timeout", "timeout", timeout=1.5)
    started = time.monotonic()
    with pytest.raises(ProviderError) as exc_info:
        await provider.analyze("p")
    assert exc_info.value.kind == ProviderErrorKind.TIMEOUT
    assert time.monotonic() - started < 15
    assert len(records()) == 2  # 시간 초과는 한 번 재시도한다


async def test_only_one_run_at_a_time(fake, monkeypatch) -> None:
    make, _ = fake
    provider = make("ok")
    running = 0
    peak = 0
    original = provider._run_once

    async def tracked(prompt):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        try:
            await asyncio.sleep(0.05)
            return await original(prompt)
        finally:
            running -= 1

    monkeypatch.setattr(provider, "_run_once", tracked)
    await asyncio.gather(*(provider.analyze("p") for _ in range(3)))
    assert peak == 1


async def test_missing_executable_is_unavailable(tmp_path) -> None:
    provider = CodexProvider(command=[str(tmp_path / "no-such-codex")])
    with pytest.raises(ProviderError) as exc_info:
        await provider.analyze("p")
    assert exc_info.value.kind == ProviderErrorKind.UNAVAILABLE


def test_error_messages_do_not_contain_stderr_or_prompt() -> None:
    err = ProviderError(ProviderErrorKind.AUTH, "종료 코드 1")
    assert str(err) == "AUTH: 종료 코드 1"
    assert classify_failure(1, "429 Too Many Requests") == ProviderErrorKind.USAGE_LIMIT
    assert classify_failure(1, "401 Unauthorized") == ProviderErrorKind.AUTH
    assert classify_failure(1, "segfault") == ProviderErrorKind.UNAVAILABLE


def test_command_string_is_split_without_shell() -> None:
    provider = CodexProvider(
        command="sudo -n -H -u bongpal-ai /usr/local/bin/bongpal-codex {timeout}"
    )
    argv = provider.build_argv("/tmp/w", "/tmp/o/result.json")
    assert argv[:6] == ["sudo", "-n", "-H", "-u", "bongpal-ai", "/usr/local/bin/bongpal-codex"]
    assert argv[6:8] == ["300", "exec"]  # 래퍼가 bongpal-ai 쪽에서 시간 제한을 건다


def test_inner_timeout_is_whole_seconds_and_fires_before_outer() -> None:
    provider = CodexProvider(command="wrapper {timeout}", timeout_seconds=1.2)
    assert provider.command == ["wrapper", "2"]
    assert provider.outer_timeout > 2 + 5  # 래퍼의 강제 종료 대기(5초)보다 늦다
    assert CodexProvider(command="codex", timeout_seconds=3).outer_timeout == 3


async def test_wrapper_timeout_exit_code_is_classified_as_timeout(fake) -> None:
    make, records = fake
    with pytest.raises(ProviderError) as exc_info:
        await make("wrapper_timeout").analyze("p")
    assert exc_info.value.kind == ProviderErrorKind.TIMEOUT
    assert len(records()) == 2


def test_create_provider_from_settings() -> None:
    from types import SimpleNamespace

    from bongpal.ai.provider import MockProvider, create_provider

    base = {
        "ai_timeout_seconds": 300,
        "codex_command": "sudo -n -H -u bongpal-ai /usr/local/bin/bongpal-codex {timeout}",
        "codex_home": "",
        "tz": "Asia/Seoul",
        "codex_model": "",
    }
    assert isinstance(create_provider(SimpleNamespace(ai_provider="mock", **base)), MockProvider)
    codex = create_provider(SimpleNamespace(ai_provider="codex", **base))
    assert isinstance(codex, CodexProvider) and codex.command[0] == "sudo"
    assert codex.codex_home is None
    with pytest.raises(ValueError):
        create_provider(SimpleNamespace(ai_provider="openai-api", **base))
