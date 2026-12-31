"""AI Provider.

구현체가 둘 이상인 유일한 인터페이스다(AGENTS.md 예외). Provider는 프롬프트를 받아 JSON 문자열을
돌려줄 뿐이고, 결과를 믿지 않는다. 검증과 반영은 `bongpal.ai.apply`가 한다.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from enum import StrEnum


class ProviderErrorKind(StrEnum):
    AUTH = "AUTH"  # 로그인 만료/없음: 재시도해도 소용없다
    USAGE_LIMIT = "USAGE_LIMIT"  # 사용 한도: 재시도해도 소용없다
    TIMEOUT = "TIMEOUT"
    INVALID_OUTPUT = "INVALID_OUTPUT"
    UNAVAILABLE = "UNAVAILABLE"  # 실행 파일 없음, 알 수 없는 실패 등

    @property
    def retryable(self) -> bool:
        return self in (ProviderErrorKind.TIMEOUT, ProviderErrorKind.INVALID_OUTPUT)


class ProviderError(Exception):
    def __init__(self, kind: ProviderErrorKind, detail: str = "") -> None:
        self.kind = kind
        self.detail = detail  # 짧은 분류 설명만. 프롬프트나 메시지 본문을 넣지 않는다.
        super().__init__(f"{kind}: {detail}" if detail else str(kind))


class AIProvider:
    name = "base"
    # False면 파이프라인이 분석을 건너뛰고 메시지를 대기 상태로 남긴다.
    can_analyze = True

    async def analyze(self, prompt: str) -> str:
        """프롬프트를 보내고 스키마에 맞춘 JSON 문자열을 돌려준다."""
        raise NotImplementedError


class MockProvider(AIProvider):
    """테스트와 CI, 그리고 AI_PROVIDER=mock 운영용.

    테스트가 응답을 주입했을 때만 분석한다. 운영의 mock은 분석하지 않는다. 빈 응답을 돌려주면
    메시지가 "분석 완료"로 표시돼 나중에 켠 Codex가 보지 못하기 때문이다.
    """

    name = "mock"

    def __init__(
        self,
        responses: list[str | dict | ProviderError] | None = None,
        responder: Callable[[str], str | dict] | None = None,
    ) -> None:
        self.can_analyze = responses is not None or responder is not None
        self.responses = list(responses or [])
        self.responder = responder
        self.prompts: list[str] = []

    async def analyze(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if self.responder is not None:
            result = self.responder(prompt)
        elif self.responses:
            result = self.responses.pop(0)
        else:
            result = {"actions": []}
        if isinstance(result, ProviderError):
            raise result
        return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)


def create_provider(settings) -> AIProvider:
    """`AI_PROVIDER` 값으로 Provider를 만든다. 모르는 값이면 ValueError(시작 거부)."""
    name = settings.ai_provider.strip().lower()
    if name == "mock":
        return MockProvider()
    if name == "codex":
        from bongpal.ai.codex import CodexProvider

        return CodexProvider(
            command=settings.codex_command,
            timeout_seconds=settings.ai_timeout_seconds,
            codex_home=settings.codex_home or None,
            tz=settings.tz,
            model=settings.codex_model or None,
        )
    raise ValueError(f"알 수 없는 AI_PROVIDER: {settings.ai_provider}")
