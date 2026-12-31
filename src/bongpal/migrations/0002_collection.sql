-- T3: 채널 제외 목록, 수집 단위(채널/스레드), 메시지, AI 호출 횟수.

-- 운영 중 관리하는 제외 목록. 최초 실행 때 .env의 EXCLUDED_CHANNELS로 한 번만 채운다(ENV_SEED).
-- target_id는 채널 또는 카테고리 ID. 카테고리면 나중에 추가되는 하위 채널도 제외된다.
CREATE TABLE IF NOT EXISTS channel_exclusions (
    target_id   TEXT PRIMARY KEY,
    target_kind TEXT NOT NULL CHECK (target_kind IN ('channel', 'category')),
    name        TEXT NOT NULL,
    reason      TEXT NOT NULL CHECK (reason IN ('ENV_SEED', 'COMMAND')),
    source      TEXT NOT NULL,   -- 'env' 또는 명령을 쓴 사용자 ID
    created_at  TEXT NOT NULL
);

-- 수집 단위. 최상위 채널(text/announcement/forum)과 그 공개 스레드/포럼 포스트.
CREATE TABLE IF NOT EXISTS sources (
    id                 TEXT PRIMARY KEY,
    top_channel_id     TEXT NOT NULL,          -- 공개 범위 판단 기준(최상위면 자기 자신)
    kind               TEXT NOT NULL,          -- text | announcement | forum | thread
    name               TEXT NOT NULL,
    state              TEXT NOT NULL CHECK (state IN ('ACTIVE', 'EXCLUDED')),
    excluded_reason    TEXT,
    checkpoint_id      TEXT,                   -- 이 ID까지는 빠짐없이 저장됐다
    first_collected_at TEXT,
    announce_pending   INTEGER NOT NULL DEFAULT 0,
    updated_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sources_top ON sources (top_channel_id);

CREATE TABLE IF NOT EXISTS messages (
    id             TEXT PRIMARY KEY,
    source_id      TEXT NOT NULL,
    top_channel_id TEXT NOT NULL,
    author_id      TEXT NOT NULL,
    author_name    TEXT NOT NULL,
    content        TEXT,                       -- NULL이면 본문을 지웠다
    created_at     TEXT NOT NULL,
    edited_at      TEXT,
    deleted_at     TEXT,
    purged_reason  TEXT,                       -- RETENTION | DELETED | EXCLUDED
    mentions       TEXT NOT NULL DEFAULT '[]', -- [{"id": "...", "name": "..."}]
    reply_to_id    TEXT,
    analyzed_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_messages_source ON messages (source_id, id);
CREATE INDEX IF NOT EXISTS idx_messages_top ON messages (top_channel_id);
CREATE INDEX IF NOT EXISTS idx_messages_pending ON messages (analyzed_at, id);

CREATE TABLE IF NOT EXISTS ai_usage (
    day   TEXT PRIMARY KEY,   -- 로컬(TZ) 날짜
    calls INTEGER NOT NULL
);
