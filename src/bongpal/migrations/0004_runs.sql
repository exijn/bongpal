-- T10: 실행 단위와 분석 결과 저장.

-- 정기 실행(날짜:morning|evening)과 /sync 한 번이 각각 한 행이다.
CREATE TABLE IF NOT EXISTS runs (
    run_key         TEXT PRIMARY KEY,
    kind            TEXT NOT NULL CHECK (kind IN ('morning', 'evening', 'sync')),
    status          TEXT NOT NULL CHECK (status IN ('RUNNING', 'DONE', 'FAILED')),
    analysis_failed INTEGER NOT NULL DEFAULT 0,
    attempts        INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

-- AI 응답을 반영 전에 저장한다. 게시만 실패해 다시 돌 때 AI를 다시 부르지 않기 위해서다.
-- 반영이 끝나면 raw를 지운다(본문에서 나온 제목 등이 남지 않게).
CREATE TABLE IF NOT EXISTS analysis_results (
    id          INTEGER PRIMARY KEY,
    run_key     TEXT NOT NULL,
    message_ids TEXT NOT NULL,          -- JSON 배열
    members     TEXT NOT NULL,          -- JSON {id: 이름}
    today       TEXT NOT NULL,
    raw         TEXT,
    applied     INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_analysis_results_run ON analysis_results (run_key, applied);
