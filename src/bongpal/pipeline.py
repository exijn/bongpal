"""정기 실행과 /sync: 수집 → 분석 → 반영 → 게시.

- 단계마다 `run_log`에 시작/끝/오류를 남긴다. 같은 run_key로 다시 돌면 이미 OK인 단계는 건너뛰고
  실패한 단계부터 이어 간다. 그래서 게시만 실패했으면 AI를 다시 부르지 않는다.
- AI 응답은 `analysis_results`에 먼저 저장하고, 반영과 "분석 완료" 표시를 한 트랜잭션에서 한다.
- 게시 전에 출력 채널의 최근 봇 메시지에서 이번 브리핑 표식을 찾아 이미 올라간 조각은 건너뛴다.
  게시 직후 기록 전에 봇이 죽어도 중복 게시하지 않는다.
- 잠금은 프로세스 메모리(asyncio.Lock)에만 있다. 강제 종료되면 함께 사라지므로 영구히 남지 않는다.
  시작할 때 RUNNING으로 남은 기록은 INTERRUPTED 실패로 정리한다.
- 매 실행 시작 시 이름 해석과 공개 범위를 다시 검사한다(수집 단계).
- AI가 실패하면 기존 DB로 브리핑하고 분석이 실패했다고만 표시한다.

Discord와 닿는 부분은 `port` 객체로 받는다(운영은 `bot.DiscordPort`, 테스트는 가짜).
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from bongpal import briefing, collector
from bongpal.ai.apply import BatchContext, apply_result
from bongpal.ai.context import build_batches
from bongpal.ai.provider import AIProvider, ProviderError
from bongpal.commands import Reply
from bongpal.db import transaction
from bongpal.timeutil import iso

logger = logging.getLogger("bongpal.pipeline")

STAGES = ("collect", "analyze", "apply", "post")
SYNC_STAGES = ("collect", "analyze", "apply")
MAX_ATTEMPTS = 3


@dataclass
class RunOutcome:
    run_key: str
    done: bool
    analysis_failed: bool
    failed_stage: str | None = None
    skipped_busy: bool = False


class StageError(Exception):
    """단계 실패. 메시지는 짧은 분류만 담는다(본문, 프롬프트 없음)."""


# --- run_log ----------------------------------------------------------------------


def stage_status(conn: sqlite3.Connection, run_key: str, stage: str) -> str | None:
    row = conn.execute(
        "SELECT status FROM run_log WHERE run_key = ? AND stage = ? ORDER BY id DESC LIMIT 1",
        (run_key, stage),
    ).fetchone()
    return row[0] if row else None


def _start_stage(conn, run_key: str, stage: str, now: datetime) -> int:
    with transaction(conn):
        cur = conn.execute(
            "INSERT INTO run_log (run_key, stage, status, started_at) VALUES (?, ?, 'RUNNING', ?)",
            (run_key, stage, iso(now)),
        )
    return cur.lastrowid


def _finish_stage(
    conn, log_id: int, status: str, now: datetime, error=None, excluded=None, detail=None
) -> None:
    with transaction(conn):
        conn.execute(
            "UPDATE run_log SET status = ?, finished_at = ?, error = ?, excluded_channels = ?,"
            " detail = ? WHERE id = ?",
            (
                status,
                iso(now),
                error,
                json.dumps(excluded or []),
                json.dumps(detail or {}, ensure_ascii=False),
                log_id,
            ),
        )


def recover_interrupted(conn: sqlite3.Connection, now: datetime) -> int:
    """이전 프로세스가 남긴 RUNNING 기록을 실패로 정리한다. 시작할 때 한 번 부른다."""
    with transaction(conn):
        cur = conn.execute(
            "UPDATE run_log SET status = 'FAILED', finished_at = ?, error = 'INTERRUPTED'"
            " WHERE status = 'RUNNING'",
            (iso(now),),
        )
        conn.execute(
            "UPDATE runs SET status = 'FAILED', updated_at = ? WHERE status = 'RUNNING'",
            (iso(now),),
        )
    return cur.rowcount


def last_post_time(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        "SELECT MAX(finished_at) FROM run_log WHERE stage = 'post' AND status = 'OK'"
    ).fetchone()
    return row[0] if row and row[0] else None


# --- 파이프라인 ---------------------------------------------------------------------


class Pipeline:
    def __init__(self, conn: sqlite3.Connection, settings, provider: AIProvider, port) -> None:
        self.conn = conn
        self.settings = settings
        self.provider = provider
        self.port = port
        self.lock = asyncio.Lock()
        self.clock = None  # 테스트에서 시각을 고정할 때 쓴다

    def now(self) -> datetime:
        from bongpal.timeutil import utcnow

        return self.clock() if self.clock else utcnow()

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.settings.tz)

    def run_key_for(self, kind: str, now: datetime) -> str:
        return f"{now.astimezone(self.tz).date().isoformat()}:{kind}"

    # --- 단계 -------------------------------------------------------------------

    async def _collect(self, run_key: str) -> tuple[list, dict]:
        resolution = await self.port.resolve()
        if not resolution.ok:
            raise StageError("CONFIG")
        stats = await collector.collect(
            self.conn,
            self.port.rest,
            resolution,
            bot_user_id=self.port.bot_user_id,
            now=self.now(),
            backfill_days=self.settings.initial_backfill_days,
            rescan_days=self.settings.rescan_days,
            retention_days=self.settings.message_retention_days,
        )
        detail = {"stored": stats.stored, "deleted": stats.deleted, "errors": len(stats.errors)}
        excluded = list(stats.newly_excluded) + [
            (cid, reason) for cid, reason in resolution.skipped if reason != "EXCLUDED"
        ]
        return excluded, detail

    async def _analyze(self, run_key: str) -> dict:
        now = self.now()
        day = now.astimezone(self.tz).date().isoformat()
        budget = self.settings.ai_max_calls_per_day - collector.ai_calls_on(self.conn, day)
        if budget <= 0:
            return {"batches": 0, "budget": 0}
        # 이전 실행에서 저장만 하고 반영 못 한 결과의 메시지는 다시 묶지 않는다.
        reserved = self._reserved_message_ids()
        batches = [
            b
            for b in build_batches(self.conn, now, self.settings.tz, max_batches=budget + 5)
            if not (set(b.message_ids) & reserved)
        ][:budget]
        done = 0
        for batch in batches:
            collector.record_ai_call(self.conn, day)
            try:
                raw = await self.provider.analyze(batch.prompt)
            except ProviderError as exc:
                raise StageError(f"AI_{exc.kind}") from None
            with transaction(self.conn):
                self.conn.execute(
                    "INSERT INTO analysis_results (run_key, message_ids, members, today, raw,"
                    " created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        run_key,
                        json.dumps(batch.message_ids),
                        json.dumps(batch.context.members, ensure_ascii=False),
                        batch.context.today.isoformat(),
                        raw,
                        iso(now),
                    ),
                )
            done += 1
        return {"batches": done, "budget": budget}

    def _reserved_message_ids(self) -> set[str]:
        ids: set[str] = set()
        for row in self.conn.execute("SELECT message_ids FROM analysis_results WHERE applied = 0"):
            ids.update(json.loads(row[0]))
        return ids

    def _apply(self) -> dict:
        """저장된 모든 미반영 결과를 반영한다(이전 실행에서 남은 것 포함)."""
        from datetime import date

        created = proposals = rejected = schema_errors = 0
        rows = self.conn.execute(
            "SELECT * FROM analysis_results WHERE applied = 0 ORDER BY id"
        ).fetchall()
        for row in rows:
            ids = json.loads(row["message_ids"])
            ctx = BatchContext(
                message_ids=set(ids),
                members=json.loads(row["members"]),
                today=date.fromisoformat(row["today"]),
            )
            now = self.now()
            with transaction(self.conn):
                report = apply_result(self.conn, row["raw"] or "", ctx, now)
                # 응답이 스키마를 어겨도 분석은 끝난 것으로 본다
                # (같은 메시지로 한도를 계속 쓰지 않게).
                collector.mark_analyzed(self.conn, ids, now)
                self.conn.execute(
                    "UPDATE analysis_results SET applied = 1, raw = NULL WHERE id = ?",
                    (row["id"],),
                )
            created += len(report.created_tasks) + len(report.created_events)
            proposals += len(report.proposals)
            rejected += len(report.rejected)
            schema_errors += 0 if report.ok else 1
        return {
            "results": len(rows),
            "created": created,
            "proposals": proposals,
            "rejected": rejected,
            "schema_errors": schema_errors,
        }

    async def _post(self, run_key: str, kind: str, analysis_failed: bool) -> dict:
        resolution = await self.port.resolve()
        if not resolution.ok or resolution.output_channel_id is None:
            raise StageError("CONFIG")
        channel_id = resolution.output_channel_id
        now = self.now()
        try:
            if kind == "morning":
                since = last_post_time(self.conn) or iso(now - timedelta(hours=12))
                b = briefing.build_morning(
                    self.conn,
                    resolution.guild_id,
                    now,
                    self.settings.tz,
                    run_key,
                    new_since=since,
                    analysis_failed=analysis_failed,
                )
            else:
                b = briefing.build_evening(
                    self.conn,
                    resolution.guild_id,
                    now,
                    self.settings.tz,
                    run_key,
                    analysis_failed=analysis_failed,
                )
        except Exception:
            logger.exception("브리핑 생성 실패")
            b = briefing.Briefing(
                chunks=[f"{briefing.GENERIC_FAILURE_TEXT}\n{briefing.marker(run_key, 1, 1)}"]
            )

        try:
            recent = await self.port.recent_bot_messages(channel_id, 50)
        except Exception:
            raise StageError("POST_CHECK") from None
        already = briefing.find_posted(recent, run_key)
        posted = 0
        for index, chunk in enumerate(b.chunks, 1):
            if index in already:
                continue
            try:
                await self.port.post(channel_id, chunk)
            except Exception:
                raise StageError("POST") from None
            posted += 1
        collector.mark_announced(self.conn, b.announced_source_ids)
        return {"chunks": len(b.chunks), "posted": posted, "already": len(already)}

    # --- 실행 -------------------------------------------------------------------

    def _ensure_run(self, run_key: str, kind: str) -> sqlite3.Row:
        now = iso(self.now())
        with transaction(self.conn):
            self.conn.execute(
                "INSERT OR IGNORE INTO runs (run_key, kind, status, created_at, updated_at)"
                " VALUES (?, ?, 'RUNNING', ?, ?)",
                (run_key, kind, now, now),
            )
            self.conn.execute(
                "UPDATE runs SET status = 'RUNNING', attempts = attempts + 1, updated_at = ?"
                " WHERE run_key = ?",
                (now, run_key),
            )
        return self.conn.execute("SELECT * FROM runs WHERE run_key = ?", (run_key,)).fetchone()

    def _set_run(self, run_key: str, status: str, analysis_failed: bool) -> None:
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE runs SET status = ?, analysis_failed = ?, updated_at = ? WHERE run_key = ?",
                (status, int(analysis_failed), iso(self.now()), run_key),
            )

    async def _run_stages(self, run_key: str, kind: str, stages: tuple[str, ...]) -> RunOutcome:
        run = self._ensure_run(run_key, kind)
        analysis_failed = bool(run["analysis_failed"])
        failed_stage: str | None = None

        for stage in stages:
            if stage_status(self.conn, run_key, stage) in ("OK", "SKIPPED"):
                continue
            if stage == "analyze" and analysis_failed:
                # 이번 실행에서 이미 분석이 실패했다. 다시 시도해 한도를 쓰지 않고 기존 DB로 간다.
                continue
            log_id = _start_stage(self.conn, run_key, stage, self.now())
            try:
                excluded, detail = None, None
                if stage == "collect":
                    excluded, detail = await self._collect(run_key)
                elif stage == "analyze":
                    if not self.provider.can_analyze:
                        # AI_PROVIDER=mock: 메시지를 대기 상태로 남겨 나중에 Codex가 분석하게 한다.
                        _finish_stage(self.conn, log_id, "SKIPPED", self.now())
                        continue
                    detail = await self._analyze(run_key)
                elif stage == "apply":
                    detail = self._apply()
                else:
                    detail = await self._post(run_key, kind, analysis_failed)
                _finish_stage(self.conn, log_id, "OK", self.now(), None, excluded, detail)
            except StageError as exc:
                _finish_stage(self.conn, log_id, "FAILED", self.now(), str(exc))
                logger.warning("실행 %s 단계 %s 실패: %s", run_key, stage, exc)
                if stage in ("collect", "analyze"):
                    # 수집이나 분석이 실패해도 기존 DB로 브리핑한다.
                    analysis_failed = True
                    self._set_run(run_key, "RUNNING", True)
                    continue
                failed_stage = stage
                break
            except Exception:
                logger.exception("실행 %s 단계 %s 예외", run_key, stage)
                _finish_stage(self.conn, log_id, "FAILED", self.now(), "UNEXPECTED")
                if stage in ("collect", "analyze"):
                    analysis_failed = True
                    self._set_run(run_key, "RUNNING", True)
                    continue
                failed_stage = stage
                break

        done = failed_stage is None
        self._set_run(run_key, "DONE" if done else "FAILED", analysis_failed)
        return RunOutcome(run_key, done, analysis_failed, failed_stage)

    async def run_scheduled(self, kind: str, run_key: str | None = None) -> RunOutcome:
        """정기 실행. 진행 중인 실행이 있으면 끝날 때까지 기다린다(겹치지 않음)."""
        async with self.lock:
            key = run_key or self.run_key_for(kind, self.now())
            row = self.conn.execute("SELECT * FROM runs WHERE run_key = ?", (key,)).fetchone()
            if row is not None and row["status"] == "DONE":
                return RunOutcome(key, True, bool(row["analysis_failed"]))
            return await self._run_stages(key, kind, STAGES)

    async def run_sync(self) -> RunOutcome:
        """/sync: 게시 없이 수집/분석/반영. 다른 실행 중이면 바로 거절한다."""
        if self.lock.locked():
            return RunOutcome("", False, False, skipped_busy=True)
        async with self.lock:
            key = f"sync:{iso(self.now())}"
            return await self._run_stages(key, "sync", SYNC_STAGES)

    async def sync_reply(self) -> Reply:
        outcome = await self.run_sync()
        if outcome.skipped_busy:
            return Reply("다른 실행이 진행 중이에요. 잠시 뒤 다시 해 주세요.")
        if outcome.analysis_failed:
            return Reply("수집은 했지만 분석 중 문제가 있었어요. `/status`로 확인해 주세요.")
        if not self.provider.can_analyze:
            return Reply("수집을 마쳤어요. AI 분석은 꺼져 있어 메시지를 대기 상태로 두었어요.")
        return Reply("수집과 분석을 마쳤어요. `/todo`, `/review`로 확인해 주세요.")

    def attempts(self, run_key: str) -> int:
        row = self.conn.execute(
            "SELECT attempts FROM runs WHERE run_key = ?", (run_key,)
        ).fetchone()
        return int(row[0]) if row else 0

    def incomplete_today(self, kind: str) -> str | None:
        key = self.run_key_for(kind, self.now())
        row = self.conn.execute("SELECT status FROM runs WHERE run_key = ?", (key,)).fetchone()
        return key if row is not None and row["status"] != "DONE" else None

    async def post_failure_notice(self, run_key: str) -> bool:
        """재시도를 다 써도 실패하면 오류 내용 없는 짧은 안내만 올린다. 이미 올렸으면 건너뛴다."""
        try:
            resolution = await self.port.resolve()
            if resolution.output_channel_id is None:
                return False
            recent = await self.port.recent_bot_messages(resolution.output_channel_id, 50)
            if briefing.find_posted(recent, run_key):
                return False
            text = f"{briefing.GENERIC_FAILURE_TEXT}\n{briefing.marker(run_key, 1, 1)}"
            await self.port.post(resolution.output_channel_id, text)
            return True
        except Exception:
            logger.exception("실패 안내 게시 실패")
            return False
