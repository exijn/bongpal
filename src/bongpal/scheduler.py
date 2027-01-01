"""정기 실행 일정(APScheduler)과 재시도.

- 아침/저녁 분석 시각에 `Pipeline.run_scheduled`를 부른다(TZ 기준). 알림은 아침에만 있다.
- 자정이 지나면 D-day가 바뀌므로 카드와 목록을 다시 맞춘다.
- 실행이 끝나지 않았으면 10분 뒤 같은 run_key로 다시 돈다. 이미 OK인 단계는 건너뛴다. 세 번 시도해도
  실패하면 로그와 `/status`에만 남긴다.
- 시작할 때 RUNNING으로 남은 기록을 정리하고 카드를 맞춘다. 오늘 분석 시각이 지났는데(3시간 이내)
  끝나지 않은 실행이 있으면 이어서 돈다(배포로 재시작된 경우).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

from bongpal.pipeline import MAX_ATTEMPTS, Pipeline, recover_interrupted

logger = logging.getLogger("bongpal.scheduler")

RETRY_DELAY = timedelta(minutes=10)
CATCH_UP_WINDOW = timedelta(hours=3)


def parse_hhmm(value: str) -> time:
    hh, mm = value.split(":")
    return time(int(hh), int(mm))


class Scheduler:
    def __init__(
        self,
        pipeline: Pipeline,
        settings,
        schedule_retry: Callable[[str, str, datetime], None] | None = None,
    ) -> None:
        self.pipeline = pipeline
        self.settings = settings
        self.tz = ZoneInfo(settings.tz)
        self.times = {
            "morning": parse_hhmm(settings.morning_briefing_time),
            "evening": parse_hhmm(settings.evening_briefing_time),
        }
        self._aps: AsyncIOScheduler | None = None
        self._schedule_retry = schedule_retry or self._aps_retry

    def start(self) -> None:
        self._aps = AsyncIOScheduler(timezone=self.tz)
        for kind, at in self.times.items():
            self._aps.add_job(
                self.run,
                CronTrigger(hour=at.hour, minute=at.minute, timezone=self.tz),
                args=[kind],
                id=f"run-{kind}",
                coalesce=True,
                misfire_grace_time=1800,
                max_instances=1,
            )
        self._aps.add_job(
            self.run,
            CronTrigger(hour=0, minute=1, timezone=self.tz),
            args=["daily"],
            id="daily",
            coalesce=True,
            misfire_grace_time=1800,
            max_instances=1,
        )
        self._aps.start()
        logger.info("스케줄러 시작: 아침 %s, 저녁 %s", self.times["morning"], self.times["evening"])

    def shutdown(self) -> None:
        if self._aps is not None and self._aps.running:
            self._aps.shutdown(wait=False)

    def _aps_retry(self, kind: str, run_key: str, when: datetime) -> None:
        assert self._aps is not None
        self._aps.add_job(
            self.run,
            DateTrigger(run_date=when),
            args=[kind, run_key],
            id=f"retry-{run_key}",
            replace_existing=True,
        )

    async def run(self, kind: str, run_key: str | None = None) -> None:
        if kind in self.times:
            outcome = await self.pipeline.run_scheduled(kind, run_key)
        else:  # start, daily
            outcome = await self.pipeline.refresh(kind, run_key)
        if outcome.done:
            return
        attempts = self.pipeline.attempts(outcome.run_key)
        if attempts < MAX_ATTEMPTS:
            when = self.pipeline.now() + RETRY_DELAY
            logger.warning(
                "실행 %s 실패(%s), %d번째 재시도 예약",
                outcome.run_key,
                outcome.failed_stage,
                attempts,
            )
            self._schedule_retry(kind, outcome.run_key, when)
        else:
            logger.error("실행 %s 재시도 한도 초과", outcome.run_key)

    def due_catch_up(self, now: datetime) -> list[str]:
        """시각이 지났는데(창 이내) 오늘 끝나지 않은(또는 시작도 안 한) 정기 실행 종류."""
        local = now.astimezone(self.tz)
        kinds = []
        for kind, at in self.times.items():
            scheduled = datetime.combine(local.date(), at, tzinfo=self.tz)
            if not (scheduled <= local <= scheduled + CATCH_UP_WINDOW):
                continue
            key = self.pipeline.run_key_for(kind, now)
            row = self.pipeline.conn.execute(
                "SELECT status FROM runs WHERE run_key = ?", (key,)
            ).fetchone()
            if row is None or row["status"] != "DONE":
                kinds.append(kind)
        return kinds

    async def startup(self) -> None:
        cleaned = recover_interrupted(self.pipeline.conn, self.pipeline.now())
        if cleaned:
            logger.warning("중단된 실행 기록 %d건을 정리했습니다", cleaned)
        missed = self.due_catch_up(self.pipeline.now())
        for kind in missed:
            logger.info("놓친 %s 실행을 이어서 합니다", kind)
            await self.run(kind)
        if not missed:
            await self.run("start")
