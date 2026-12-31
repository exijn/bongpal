"""AI 응답 스키마.

Codex `--output-schema`(엄격한 JSON Schema)와 맞추려고 Action은 평평한 구조 하나로 둔다. 모든 필드가
필수이고, 해당 없는 값은 null이다. 같은 내용을 손으로 쓴 `prompts/analysis_schema.json`이 있고,
둘이 어긋나지 않는지는 테스트가 확인한다.

이 스키마에는 삭제가 없다. AI에게 삭제를 허용하지 않는다.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "prompts" / "analysis_schema.json"

ActionType = Literal["create_task", "create_event", "update_task", "update_event"]
Status = Literal["PENDING", "IN_PROGRESS", "BLOCKED", "COMPLETED", "CANCELLED", "SCHEDULED"]


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    type: ActionType
    target_id: int | None
    title: str | None = Field(max_length=200)
    description: str | None = Field(max_length=1000)
    status: Status | None
    due_date: str | None
    start_date: str | None
    start_time: str | None
    assignee_ids: list[str] | None
    confidence: Literal["high", "low"]
    reason: str = Field(max_length=300)
    source_message_ids: list[str]


class AnalysisResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    actions: list[Action] = Field(max_length=50)


def load_json_schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
