-- 초기 스키마: migration 실행기 자체를 검증하기 위한 최소 테이블.
-- 업무/일정 도메인 테이블은 T4에서 추가한다.
CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
