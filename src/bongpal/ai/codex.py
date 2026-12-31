"""Codex CLI Provider.

`codex exec`를 하위 프로세스로 실행한다(공식 비대화형 모드, ChatGPT 로그인).
비공식 API나 쿠키는 쓰지 않고, 유료 API로 자동 전환하지 않는다.

- 셸을 거치지 않고 인자 배열로 실행한다. 프롬프트는 stdin, 결과는 `--output-schema`와
  `-o` 파일로 받는다.
- 작업 디렉터리는 매번 새로 만든 빈 임시 폴더다.
- 환경 변수는 허용 목록에 있는 것만 넘긴다. Discord 토큰은 절대 넘기지 않는다.
- 운영에서는 `CODEX_COMMAND`로 `sudo -n -H -u bongpal-ai /usr/local/bin/bongpal-codex {timeout}`을
  써서 별도 OS 사용자로 실행한다. 그 사용자는 봇의 `/proc/<pid>/environ`, DB, 봇 파일을 읽을 수
  없다(결정 기록 참고).
- 봇은 다른 사용자의 프로세스를 죽일 수 없으므로 시간 제한은 `bongpal-codex`(deploy/)가 그 사용자
  안에서 강제하고 종료 코드 124로 알린다. 명령에 `{timeout}`이 있으면 초 단위 제한으로 바꾸고, 봇 쪽
  제한은 그보다 늦게 도는 보조 수단으로만 쓴다.
- 동시에 하나만 실행한다.
- stderr에는 프롬프트가 섞일 수 있으므로 로그에 남기지 않고, 오류 분류에만 쓴다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import shlex
import shutil
import signal
import tempfile
from pathlib import Path

from pydantic import ValidationError

from bongpal.ai.provider import AIProvider, ProviderError, ProviderErrorKind
from bongpal.ai.schema import SCHEMA_PATH, AnalysisResult

logger = logging.getLogger("bongpal.ai.codex")

SAFE_PATH = "/usr/local/bin:/usr/bin:/bin"
MAX_ATTEMPTS = 2
TIMEOUT_PLACEHOLDER = "{timeout}"
TIMEOUT_EXIT_CODE = 124  # deploy/bongpal-codex가 시간 초과로 끝낼 때
OUTER_MARGIN_SECONDS = 30  # 안쪽 제한(+ 강제 종료 대기)이 먼저 끝나도록 봇 쪽 제한에 더하는 여유
KILL_WAIT_SECONDS = 10

# 공식 문서에 exit code와 오류 문구가 정해져 있지 않아 stderr 패턴으로 분류한다.
# 못 맞추면 UNAVAILABLE.
_AUTH_PATTERNS = re.compile(
    r"not logged in|please log ?in|codex login|unauthori[sz]ed|\b401\b|authentication|"
    r"token (?:has )?expired|refresh token|sign in again",
    re.IGNORECASE,
)
_USAGE_PATTERNS = re.compile(
    r"usage limit|rate limit|\b429\b|quota|too many requests|limit reached|try again (?:in|at)",
    re.IGNORECASE,
)


def classify_failure(returncode: int, stderr: str) -> ProviderErrorKind:
    if _USAGE_PATTERNS.search(stderr):
        return ProviderErrorKind.USAGE_LIMIT
    if _AUTH_PATTERNS.search(stderr):
        return ProviderErrorKind.AUTH
    return ProviderErrorKind.UNAVAILABLE


def build_env(codex_home: str | None, tz: str) -> dict[str, str]:
    """하위 프로세스 환경. os.environ을 복사하지 않고 필요한 값만 새로 만든다."""
    env = {
        "PATH": SAFE_PATH,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": tz,
        "NO_COLOR": "1",
    }
    if codex_home:
        env["CODEX_HOME"] = codex_home
        env["HOME"] = str(Path(codex_home).parent)
    if os.name == "nt":  # 개발 PC(Windows) 테스트에서 Python을 띄우는 데 필요하다
        env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", r"C:\Windows")
    return env


class CodexProvider(AIProvider):
    name = "codex"

    def __init__(
        self,
        *,
        command: list[str] | str = "codex",
        timeout_seconds: float = 300,
        codex_home: str | None = None,
        tz: str = "Asia/Seoul",
        schema_path: Path = SCHEMA_PATH,
        model: str | None = None,
    ) -> None:
        parts = shlex.split(command) if isinstance(command, str) else list(command)
        inner_timeout = TIMEOUT_PLACEHOLDER in parts
        limit = str(max(1, math.ceil(timeout_seconds)))
        self.command = [limit if p == TIMEOUT_PLACEHOLDER else p for p in parts]
        self.timeout_seconds = timeout_seconds
        self.outer_timeout = timeout_seconds + (OUTER_MARGIN_SECONDS if inner_timeout else 0)
        self.codex_home = codex_home or None
        self.tz = tz
        self.schema_path = schema_path
        self.model = model or None
        self._lock = asyncio.Lock()

    def build_argv(self, workdir: str, output_file: str) -> list[str]:
        argv = [
            *self.command,
            "exec",
            "--sandbox",
            "read-only",
            "--ephemeral",
            "--skip-git-repo-check",
            "--ignore-user-config",
            "--ignore-rules",
            "--web-search",
            "disabled",
            "--color",
            "never",
            "--cd",
            workdir,
            "--output-schema",
            str(self.schema_path),
            "-o",
            output_file,
        ]
        if self.model:
            argv += ["--model", self.model]
        argv.append("-")  # 프롬프트는 stdin
        return argv

    async def analyze(self, prompt: str) -> str:
        async with self._lock:  # 동시에 하나만
            for attempt in range(1, MAX_ATTEMPTS + 1):
                try:
                    return await self._run_once(prompt)
                except ProviderError as exc:
                    logger.warning("Codex 실패: %s (시도 %d/%d)", exc.kind, attempt, MAX_ATTEMPTS)
                    if not exc.kind.retryable or attempt == MAX_ATTEMPTS:
                        raise
        raise AssertionError("unreachable")

    async def _run_once(self, prompt: str) -> str:
        workdir = tempfile.mkdtemp(prefix="bongpal-codex-")
        outdir = tempfile.mkdtemp(prefix="bongpal-codex-out-")
        try:
            # 별도 OS 사용자가 들어가고(작업 폴더) 결과를 쓸 수(결과 폴더) 있어야 한다.
            # 목록은 못 본다.
            os.chmod(workdir, 0o711)
            os.chmod(outdir, 0o733)
            output_file = os.path.join(outdir, "result.json")
            argv = self.build_argv(workdir, output_file)
            kwargs = {}
            if os.name == "posix":
                kwargs["start_new_session"] = True
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=workdir,
                    env=build_env(self.codex_home, self.tz),
                    **kwargs,
                )
            except (FileNotFoundError, PermissionError):
                raise ProviderError(ProviderErrorKind.UNAVAILABLE, "codex 실행 파일 없음") from None

            try:
                _, stderr = await asyncio.wait_for(
                    proc.communicate(prompt.encode("utf-8")), timeout=self.outer_timeout
                )
            except TimeoutError:
                self._kill(proc)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=KILL_WAIT_SECONDS)
                except TimeoutError:
                    logger.error("Codex 프로세스가 강제 종료되지 않음")
                raise ProviderError(ProviderErrorKind.TIMEOUT, "시간 초과") from None

            if proc.returncode == TIMEOUT_EXIT_CODE:
                raise ProviderError(ProviderErrorKind.TIMEOUT, "시간 초과")
            if proc.returncode != 0:
                kind = classify_failure(proc.returncode, stderr.decode("utf-8", "replace"))
                raise ProviderError(kind, f"종료 코드 {proc.returncode}")

            try:
                raw = Path(output_file).read_text(encoding="utf-8")
            except OSError:
                raise ProviderError(ProviderErrorKind.INVALID_OUTPUT, "결과 파일 없음") from None
            try:
                AnalysisResult.model_validate_json(raw)
            except (ValidationError, json.JSONDecodeError):
                raise ProviderError(ProviderErrorKind.INVALID_OUTPUT, "스키마 불일치") from None
            return raw
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
            shutil.rmtree(outdir, ignore_errors=True)

    @staticmethod
    def _kill(proc: asyncio.subprocess.Process) -> None:
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except (ProcessLookupError, PermissionError):
            pass  # sudo가 root로 떠 있으면 봇이 죽일 수 없다. 안쪽 제한이 정리한다.
