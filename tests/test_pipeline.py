"""T10 스케줄러와 실패 복구 테스트. 가짜 Discord 포트와 Mock Provider만 쓴다."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from bongpal import cards, collector, commands, items, people
from bongpal.ai.provider import (
    MockProvider,
    ProviderError,
    ProviderErrorKind,
    create_provider,
)
from bongpal.items import Actor
from bongpal.pipeline import MORNING_STAGES, Pipeline, recover_interrupted, stage_status
from bongpal.scheduler import Scheduler
from tests.fakes import (
    FakeBoardPort,
    ch,
    days_ago,
    msg_id,
    person,
    raw_message,
)

SETTINGS = SimpleNamespace(
    tz="Asia/Seoul",
    initial_backfill_days=14,
    rescan_days=7,
    message_retention_days=30,
    ai_max_calls_per_day=10,
    morning_briefing_time="07:30",
    evening_briefing_time="21:30",
)
CHANNELS = [ch("out", "briefing"), ch("pub", "잡담")]


def quiet() -> MockProvider:
    """분석은 하지만 제안은 하지 않는 가짜 AI."""
    return MockProvider(responder=lambda prompt: {"actions": []})


class Crash(BaseException):
    """프로세스가 강제 종료된 것처럼 모든 except Exception을 지나쳐 빠져나간다."""


def _action(mid: str, title: str) -> dict:
    return {
        "actions": [
            {
                "type": "create_item",
                "target_id": None,
                "title": title,
                "status": None,
                "date": "2026-12-02",
                "time": None,
                "assignees": [],
                "confidence": "high",
                "reason": "요청과 수락",
                "source_message_ids": [mid],
            }
        ]
    }


def _make(db, now, provider=None, settings=SETTINGS):
    port = FakeBoardPort(db, CHANNELS)
    pipe = Pipeline(db, settings, provider or quiet(), port)
    pipe.clock = lambda: now
    return pipe, port


def _seed_message(port, now, content="금요일까지 포스터 부탁해요 / 넵") -> str:
    at = days_ago(now, 0.5)
    mid = msg_id(at)
    port.rest.add("pub", raw_message(mid, "pub", content, at))
    return mid


def _alarms(port) -> list:
    return [m for m in port.messages.values() if "일정 알림" in m.text]


async def test_full_morning_run_makes_card_index_and_reminder(db, now) -> None:
    provider = MockProvider(
        responder=lambda p: _action(
            json.loads(p.split("<discord_messages>\n")[1].split("\n")[0])["id"], "포스터 만들기"
        )
    )
    pipe, port = _make(db, now, provider)
    mid = _seed_message(port, now)

    outcome = await pipe.run_scheduled("morning")

    assert outcome.done and not outcome.analysis_failed
    key = "2026-12-01:morning"
    assert {stage_status(db, key, s) for s in MORNING_STAGES} == {"OK"}
    [item] = items.list_items(db)
    assert item.title == "포스터 만들기" and item.source_message_ids == [mid]
    index, card, alarm = port.texts()
    assert "포스터 만들기" in index and "포스터 만들기" in card
    assert "내일이에요" in alarm and "포스터 만들기" in alarm
    assert collector.pending_messages(db) == []
    assert db.execute("SELECT raw FROM analysis_results").fetchone()[0] is None  # 반영 후 지운다

    again = await pipe.run_scheduled("morning")  # 같은 날 다시 불려도 아무것도 안 한다
    assert again.done and len(port.messages) == 3 and len(provider.prompts) == 1


async def test_no_reminder_when_nothing_is_due_or_in_the_evening(db, now) -> None:
    items.create(db, title="이틀 뒤", date="2026-12-03", actor=Actor.ai(), now=now)
    pipe, port = _make(db, now)
    await pipe.run_scheduled("morning")
    assert _alarms(port) == []
    items.create(db, title="내일", date="2026-12-02", actor=Actor.ai(), now=now)
    await pipe.run_scheduled("evening")
    assert _alarms(port) == [] and len(port.messages) == 3


async def test_people_come_from_server_or_one_by_one(db, now) -> None:
    pipe, port = _make(db, now)
    port.rest.people = [person("u-1", "1101 이도윤"), person("u-2", "1102 박하린")]
    _seed_message(port, now)
    await pipe.run_sync()
    assert set(people.members(db)) == {"u-1", "u-2"}
    db.execute("DELETE FROM members")
    db.commit()
    pipe.clock = lambda: now + timedelta(minutes=1)
    port.rest.members_intent = False  # 포털에서 Intent가 꺼져 있다: 대화에 나온 사람만
    assert (await pipe.run_sync()).done
    assert people.members(db) == {"u-1": "1101 이도윤"}


async def test_fill_runs_once_within_budget_and_continues_next_day(db, now) -> None:
    fill = {
        "type": "update_item",
        "title": None,
        "status": None,
        "date": None,
        "time": None,
        "confidence": "high",
        "reason": "자원",
        "source_message_ids": [],
    }
    provider = MockProvider(responses=[])
    settings = SimpleNamespace(**{**vars(SETTINGS), "ai_max_calls_per_day": 1})
    pipe, port = _make(db, now, provider, settings)
    port.rest.people = [person("u-1", "1101 이도윤")]
    mid = _seed_message(port, now, "내가 할게")
    await pipe.run_sync()  # 수집과 분석에 오늘 한도를 다 쓴다
    i = items.create(db, title="현수막", source_message_ids=[mid], actor=Actor.ai(), now=now)
    db.execute(
        "INSERT OR REPLACE INTO app_meta (key, value) VALUES ('fill_pending', ?)", (f"[{i}]",)
    )
    db.commit()
    await pipe.refresh("start")
    assert len(provider.prompts) == 1 and items.get(db, i).assignees == []

    person_ = {"how": "speaker", "message_id": mid, "name": None}
    provider.responses = [{"actions": [{**fill, "target_id": i, "assignees": [person_]}]}]
    pipe.clock = lambda: now + timedelta(days=1)
    await pipe.refresh("daily")
    assert items.get(db, i).assignees == [("u-1", "1101 이도윤")]
    assert any("이도윤" in t for t in port.texts())
    await pipe.refresh("daily")
    assert len(provider.prompts) == 2  # 한 번 물어본 일정은 다시 묻지 않는다


async def test_production_mock_leaves_messages_pending_for_codex(db, now) -> None:
    """회귀: AI_PROVIDER=mock이 메시지를 분석 완료로 표시해 Codex가 보지 못했다."""
    mock = create_provider(SimpleNamespace(ai_provider="mock"))
    pipe, port = _make(db, now, mock)
    mid = _seed_message(port, now)

    outcome = await pipe.run_scheduled("morning")

    assert outcome.done and not outcome.analysis_failed
    assert stage_status(db, "2026-12-01:morning", "analyze") == "SKIPPED"
    assert mock.prompts == [] and collector.ai_calls_on(db, "2026-12-01") == 0
    assert [m["id"] for m in collector.pending_messages(db)] == [mid]
    assert "꺼져" in (await pipe.sync_reply()).text

    pipe.provider = MockProvider(responses=[_action(mid, "포스터 만들기")])  # Codex로 전환
    pipe.clock = lambda: now + timedelta(minutes=5)
    assert "마쳤어요" in (await pipe.sync_reply()).text
    assert [i.title for i in items.list_items(db)] == ["포스터 만들기"]
    assert collector.pending_messages(db) == []


async def test_apply_failure_rolls_back_analyzed_mark(db, now, monkeypatch) -> None:
    """회귀: mark_analyzed가 바깥 트랜잭션을 먼저 커밋하면 업무 반영과 표시가 어긋난다."""
    original = collector.mark_analyzed

    def then_fail(*args):
        original(*args)
        raise RuntimeError("반영 중 오류")

    seen = {}
    provider = MockProvider(responder=lambda p: _action(seen["mid"], "포스터 만들기"))
    pipe, port = _make(db, now, provider)
    seen["mid"] = _seed_message(port, now)
    monkeypatch.setattr(collector, "mark_analyzed", then_fail)
    first = await pipe.run_scheduled("morning")

    assert first.failed_stage == "apply"
    assert items.list_items(db) == [] and len(collector.pending_messages(db)) == 1

    monkeypatch.setattr(collector, "mark_analyzed", original)
    assert (await pipe.run_scheduled("morning")).done
    assert len(items.list_items(db)) == 1 and len(provider.prompts) == 1


async def test_card_failure_retry_does_not_call_ai_again(db, now) -> None:
    provider = quiet()
    pipe, port = _make(db, now, provider)
    _seed_message(port, now)
    port.fail_sends = 1

    first = await pipe.run_scheduled("morning")
    assert not first.done and first.failed_stage == "board"
    assert (await pipe.run_scheduled("morning")).done
    assert len(provider.prompts) == 1 and len(port.messages) == 1  # 목록만


async def test_crash_after_reminder_before_record_does_not_duplicate(db, now) -> None:
    i = items.create(db, title="내일", date="2026-12-02", actor=Actor.ai(), now=now)
    pipe, port = _make(db, now)
    await pipe.run_sync()
    port.crash_after_send = Crash()
    with pytest.raises(Crash):
        await pipe.run_scheduled("morning")
    assert len(_alarms(port)) == 1
    assert db.execute("SELECT COUNT(*) FROM reminders").fetchone()[0] == 0

    # 재시작: 새 파이프라인(새 잠금), 중단 기록 정리 후 이어서 실행
    restarted = Pipeline(db, SETTINGS, quiet(), port)
    restarted.clock = lambda: now
    assert recover_interrupted(db, now) == 1
    assert (await restarted.run_scheduled("morning")).done
    assert len(_alarms(port)) == 1  # 중복 게시 없음
    assert [tuple(r)[:3] for r in db.execute("SELECT * FROM reminders")] == [
        (i, "2026-12-02", "D1")
    ]


async def test_daily_refresh_updates_d_day_without_analysis(db, now) -> None:
    items.create(db, title="포스터", date="2026-12-05", actor=Actor.ai(), now=now)
    provider = quiet()
    pipe, port = _make(db, now, provider)
    await pipe.refresh("start")
    assert "D-4" in port.texts()[1]
    before = list(port.messages)
    pipe.clock = lambda: now + timedelta(days=1)
    await pipe.refresh("daily")
    assert list(port.messages) == before and "D-3" in port.texts()[1]
    assert provider.prompts == []


async def test_crash_mid_run_leaves_no_permanent_lock(db, now) -> None:
    class CrashingProvider(MockProvider):
        async def analyze(self, prompt: str) -> str:
            raise Crash()

    pipe, port = _make(db, now, CrashingProvider(responses=[]))
    _seed_message(port, now)
    with pytest.raises(Crash):
        await pipe.run_scheduled("morning")
    assert not pipe.lock.locked()  # 같은 프로세스에서도 잠금이 풀린다

    recover_interrupted(db, now)
    assert db.execute("SELECT COUNT(*) FROM run_log WHERE status = 'RUNNING'").fetchone()[0] == 0
    pipe.provider = quiet()
    assert (await pipe.run_scheduled("morning")).done


async def test_ai_failure_still_updates_cards_and_reminds(db, now) -> None:
    items.create(db, title="기존 일정", date="2026-12-02", actor=Actor.ai(), now=now)
    provider = MockProvider(responses=[ProviderError(ProviderErrorKind.AUTH, "종료 코드 1")])
    pipe, port = _make(db, now, provider)
    _seed_message(port, now)

    outcome = await pipe.run_scheduled("morning")

    assert outcome.done and outcome.analysis_failed
    assert len(_alarms(port)) == 1 and len(port.messages) == 3
    assert "AUTH" not in "".join(port.texts())
    assert len(collector.pending_messages(db)) == 1  # 분석 못 한 메시지는 다음에 다시
    row = db.execute(
        "SELECT error FROM run_log WHERE stage = 'analyze' ORDER BY id DESC"
    ).fetchone()
    assert row[0] == "AI_AUTH"  # /status에서 볼 수 있다


async def test_ai_budget_spreads_backfill_over_days(db, now) -> None:
    settings = SimpleNamespace(**{**vars(SETTINGS), "ai_max_calls_per_day": 1})
    provider = quiet()
    pipe, port = _make(db, now, provider, settings)
    for i in range(400):
        at = days_ago(now, 10) + timedelta(minutes=i)
        port.rest.add("pub", raw_message(msg_id(at), "pub", "가" * 400, at))

    await pipe.run_scheduled("morning")
    await pipe.run_scheduled("evening")  # 같은 날: 한도를 다 써서 분석하지 않는다
    assert len(provider.prompts) == 1
    left = len(collector.pending_messages(db))
    assert 0 < left < 400

    pipe.clock = lambda: now + timedelta(days=1)
    await pipe.run_scheduled("morning")
    assert len(provider.prompts) == 2
    assert len(collector.pending_messages(db)) < left


async def test_sync_and_scheduled_runs_do_not_overlap(db, now) -> None:
    gate = asyncio.Event()

    class SlowProvider(MockProvider):
        async def analyze(self, prompt: str) -> str:
            await gate.wait()
            return await super().analyze(prompt)

    pipe, port = _make(db, now, SlowProvider(responses=[]))
    _seed_message(port, now)
    running = asyncio.create_task(pipe.run_scheduled("morning"))
    await asyncio.sleep(0.05)

    busy = await pipe.sync_reply()
    assert "진행 중" in busy.text

    second = asyncio.create_task(pipe.run_scheduled("morning"))  # 기다렸다가 이어서 한다
    await asyncio.sleep(0.05)
    assert not second.done()
    gate.set()
    assert (await running).done and (await second).done
    assert len(port.messages) == 1

    reply = await pipe.sync_reply()
    assert "마쳤어요" in reply.text


async def test_channel_exclude_applies_before_next_scheduled_run(db, now) -> None:
    pipe, port = _make(db, now)
    mid = _seed_message(port, now)
    await pipe.run_sync()
    items.create(db, title="잡담 일정", source_message_ids=[mid], actor=Actor.ai(), now=now)
    pipe.clock = lambda: now + timedelta(minutes=1)
    await pipe.run_sync()
    assert any("잡담 일정" in t for t in port.texts())
    admin = Actor("user", "u-admin", is_admin=True, is_member=True)

    res = await port.resolve()
    commands.channel_exclude(db, admin, now, res, "잡담")  # 정기 실행을 기다리지 않는다

    assert db.execute("SELECT content FROM messages").fetchone()[0] is None
    port.rest.calls.clear()
    await pipe.run_scheduled("morning")
    assert "pub" not in port.rest.calls
    assert not any("잡담 일정" in t for t in port.texts())


async def test_scheduler_retries_three_times_then_stops_quietly(db, now) -> None:
    pipe, port = _make(db, now)
    retries: list[tuple[str, str]] = []
    sched = Scheduler(pipe, SETTINGS, schedule_retry=lambda k, key, when: retries.append((k, key)))
    port.fail_sends = 10

    await sched.run("morning")
    await sched.run("morning", "2026-12-01:morning")
    await sched.run("morning", "2026-12-01:morning")
    assert retries == [("morning", "2026-12-01:morning")] * 2
    assert port.messages == {}  # 실패 안내를 채널에 올리지 않는다


async def test_startup_recovers_and_catches_up_missed_run(db, now) -> None:
    # KST 08:00, 아침(07:30) 실행이 배포 재시작으로 끊겼다.
    at = now.replace(hour=23, minute=0) - timedelta(days=1)
    pipe, port = _make(db, at)
    sched = Scheduler(pipe, SETTINGS, schedule_retry=lambda *a: None)
    db.execute(
        "INSERT INTO runs (run_key, kind, status, created_at, updated_at)"
        " VALUES ('2026-12-01:morning', 'morning', 'RUNNING', 'x', 'x')"
    )
    db.execute(
        "INSERT INTO run_log (run_key, stage, status, started_at)"
        " VALUES ('2026-12-01:morning', 'collect', 'RUNNING', 'x')"
    )
    db.commit()

    assert sched.due_catch_up(at) == ["morning"]
    await sched.startup()

    assert cards.identify((await port.own_messages("out"))[-1]) == ("index", 0)
    assert sched.due_catch_up(at) == []
    late = at + timedelta(hours=5)
    assert sched.due_catch_up(late) == []  # 창(3시간)이 지나면 따라잡지 않는다


async def test_startup_refreshes_cards_when_nothing_was_missed(db, now) -> None:
    items.create(db, title="포스터", actor=Actor.ai(), now=now)
    provider = quiet()
    pipe, port = _make(db, now, provider)
    await Scheduler(pipe, SETTINGS, schedule_retry=lambda *a: None).startup()
    assert len(port.messages) == 2 and provider.prompts == []


async def test_failed_startup_refresh_is_retried(db, now) -> None:
    items.create(db, title="포스터", actor=Actor.ai(), now=now)
    pipe, port = _make(db, now)
    retries: list[tuple[str, str]] = []
    sched = Scheduler(pipe, SETTINGS, schedule_retry=lambda k, key, when: retries.append((k, key)))
    port.fail_sends = 1
    await sched.startup()
    [(kind, key)] = retries
    assert kind == "start" and port.messages == {}
    await sched.run(kind, key)
    assert len(port.messages) == 2 and len(retries) == 1
