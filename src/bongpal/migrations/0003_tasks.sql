-- T4: 업무, 일정, 근거, 변경 이력, 검토 제안, 실행 이력.

CREATE TABLE IF NOT EXISTS tasks (
    id            INTEGER PRIMARY KEY,
    title         TEXT NOT NULL,
    description   TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'PENDING'
                  CHECK (status IN ('PENDING', 'IN_PROGRESS', 'BLOCKED', 'COMPLETED', 'CANCELLED')),
    due_date      TEXT,                          -- YYYY-MM-DD (TZ 기준), 모르면 NULL
    origin        TEXT NOT NULL CHECK (origin IN ('AI', 'MANUAL')),
    created_by    TEXT NOT NULL,                 -- 'ai' 또는 사용자 ID
    manual_fields TEXT NOT NULL DEFAULT '[]',    -- 사람이 정한 필드 이름 목록
    version       INTEGER NOT NULL DEFAULT 1,
    dedupe_key    TEXT UNIQUE,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    completed_at  TEXT
);

CREATE TABLE IF NOT EXISTS task_assignees (
    task_id      INTEGER NOT NULL REFERENCES tasks (id),
    user_id      TEXT NOT NULL,
    display_name TEXT NOT NULL,
    PRIMARY KEY (task_id, user_id)
);

CREATE TABLE IF NOT EXISTS events (
    id            INTEGER PRIMARY KEY,
    title         TEXT NOT NULL,
    description   TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'SCHEDULED' CHECK (status IN ('SCHEDULED', 'CANCELLED')),
    start_date    TEXT NOT NULL,                 -- YYYY-MM-DD
    start_time    TEXT,                          -- HH:MM, 모르면 NULL
    origin        TEXT NOT NULL CHECK (origin IN ('AI', 'MANUAL')),
    created_by    TEXT NOT NULL,
    manual_fields TEXT NOT NULL DEFAULT '[]',
    version       INTEGER NOT NULL DEFAULT 1,
    dedupe_key    TEXT UNIQUE,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

-- 업무/일정의 근거 메시지
CREATE TABLE IF NOT EXISTS item_sources (
    item_type  TEXT NOT NULL CHECK (item_type IN ('task', 'event')),
    item_id    INTEGER NOT NULL,
    message_id TEXT NOT NULL,
    PRIMARY KEY (item_type, item_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_item_sources_msg ON item_sources (message_id);

-- 모든 변경: 누가, 언제, 무엇을
CREATE TABLE IF NOT EXISTS change_log (
    id          INTEGER PRIMARY KEY,
    item_type   TEXT NOT NULL,
    item_id     INTEGER NOT NULL,
    action      TEXT NOT NULL,                   -- create | update
    field       TEXT,
    old_value   TEXT,
    new_value   TEXT,
    actor_type  TEXT NOT NULL CHECK (actor_type IN ('ai', 'user', 'system')),
    actor_id    TEXT NOT NULL,
    proposal_id INTEGER,
    at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_change_log_item ON change_log (item_type, item_id);

-- 검토가 필요한 AI 제안 (PLAN "업무 반영" 참고)
CREATE TABLE IF NOT EXISTS proposals (
    id             INTEGER PRIMARY KEY,
    item_type      TEXT NOT NULL CHECK (item_type IN ('task', 'event')),
    kind           TEXT NOT NULL CHECK (kind IN ('create', 'update')),
    target_id      INTEGER,                      -- create면 NULL
    target_version INTEGER,                      -- create면 NULL
    proposed       TEXT NOT NULL,                -- JSON: 바꾸려는 필드와 값
    reason         TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'PENDING'
                   CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED', 'STALE')),
    dedupe_key     TEXT NOT NULL UNIQUE,
    created_at     TEXT NOT NULL,
    decided_at     TEXT,
    decided_by     TEXT,
    result_note    TEXT,
    result_item_id INTEGER,
    CHECK ((kind = 'create') = (target_id IS NULL))
);
CREATE INDEX IF NOT EXISTS idx_proposals_status ON proposals (status);

CREATE TABLE IF NOT EXISTS proposal_sources (
    proposal_id INTEGER NOT NULL REFERENCES proposals (id),
    message_id  TEXT NOT NULL,
    PRIMARY KEY (proposal_id, message_id)
);

-- 실행 이력: 정기 실행/sync의 단계별 기록
CREATE TABLE IF NOT EXISTS run_log (
    id                INTEGER PRIMARY KEY,
    run_key           TEXT NOT NULL,             -- 예: 2026-12-01:morning, sync:<시각>
    stage             TEXT NOT NULL,             -- collect | analyze | apply | post
    status            TEXT NOT NULL CHECK (status IN ('RUNNING', 'OK', 'FAILED', 'SKIPPED')),
    started_at        TEXT NOT NULL,
    finished_at       TEXT,
    error             TEXT,                      -- 짧은 오류 분류만 (본문, 프롬프트 없음)
    excluded_channels TEXT NOT NULL DEFAULT '[]',-- 이번에 제외된 [채널 ID, 사유]
    detail            TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_run_log_key ON run_log (run_key, stage);
