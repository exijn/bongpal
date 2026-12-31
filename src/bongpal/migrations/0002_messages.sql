-- 채널 레지스트리, 채널별 수집 체크포인트, 수집한 메시지.
CREATE TABLE IF NOT EXISTS channels (
    channel_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    parent_id TEXT,
    first_seen_at TEXT NOT NULL DEFAULT (datetime('now')),
    mention_pending INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS channel_checkpoints (
    channel_id TEXT PRIMARY KEY REFERENCES channels (channel_id),
    last_message_id TEXT,
    last_synced_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS messages (
    message_id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL REFERENCES channels (channel_id),
    author_id TEXT NOT NULL,
    content TEXT,
    created_at TEXT NOT NULL,
    edited_at TEXT,
    deleted_at TEXT,
    content_purged_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_messages_channel_created ON messages (channel_id, created_at);
