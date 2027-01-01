-- 업무(tasks)와 일정(events)을 "일정"(items) 하나로 합친다.
-- 업무 번호는 그대로 두고, 일정 번호는 예전 업무 번호와 겹치지 않게 뒤로 민다.
-- 막힘은 진행 중으로, 취소는 숨김으로 옮긴다. 변경 기록과 사람이 고친 표시는 그대로 가져온다.

CREATE TABLE members (
    user_id    TEXT PRIMARY KEY,
    name       TEXT NOT NULL,                 -- 서버 닉네임
    roles      TEXT NOT NULL DEFAULT '[]',    -- 역할 ID JSON 배열
    updated_at TEXT NOT NULL
);

CREATE TABLE departments (
    role_id TEXT PRIMARY KEY,
    name    TEXT NOT NULL,
    active  INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE department_channels (
    channel_id TEXT PRIMARY KEY,
    role_id    TEXT,                          -- NULL이면 사람이 "부서 없음"으로 정했다
    manual     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE items (
    id            INTEGER PRIMARY KEY,
    title         TEXT NOT NULL,
    description   TEXT NOT NULL DEFAULT '',   -- 예전 업무의 설명. 새로 쓰지 않는다.
    status        TEXT NOT NULL DEFAULT 'TODO' CHECK (status IN ('TODO', 'DOING', 'DONE')),
    date          TEXT,                       -- YYYY-MM-DD, 모르면 NULL
    time          TEXT,                       -- HH:MM, 모르면 NULL
    department    TEXT,                       -- departments.role_id, 미확인이면 NULL
    hidden        TEXT CHECK (hidden IN ('NOT_ITEM', 'CANCELLED')),
    origin        TEXT NOT NULL CHECK (origin IN ('AI', 'MANUAL')),
    created_by    TEXT NOT NULL,
    manual_fields TEXT NOT NULL DEFAULT '[]',
    dedupe_key    TEXT UNIQUE,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TABLE item_assignees (
    item_id      INTEGER NOT NULL REFERENCES items (id),
    user_id      TEXT NOT NULL,
    display_name TEXT NOT NULL,
    PRIMARY KEY (item_id, user_id)
);

CREATE TABLE cards (
    item_id    INTEGER PRIMARY KEY REFERENCES items (id),
    message_id TEXT NOT NULL,
    rendered   TEXT NOT NULL DEFAULT ''       -- 마지막으로 보낸 모양의 해시. 같으면 다시 고치지 않는다.
);

CREATE TABLE reminders (
    item_id INTEGER NOT NULL REFERENCES items (id),
    date    TEXT NOT NULL,
    kind    TEXT NOT NULL CHECK (kind IN ('D3', 'D1', 'AFTER')),
    sent_at TEXT NOT NULL,
    PRIMARY KEY (item_id, date, kind)
);

CREATE TEMP TABLE _shift AS
SELECT MAX(
    COALESCE((SELECT MAX(id) FROM tasks), 0),
    COALESCE((SELECT MAX(item_id) FROM change_log WHERE item_type = 'task'), 0),
    COALESCE((SELECT MAX(target_id) FROM proposals WHERE item_type = 'task'), 0),
    COALESCE((SELECT MAX(result_item_id) FROM proposals WHERE item_type = 'task'), 0)
) AS n;

CREATE TEMP TABLE _status (old TEXT PRIMARY KEY, new TEXT);
INSERT INTO _status VALUES ('PENDING', 'TODO'), ('IN_PROGRESS', 'DOING'), ('BLOCKED', 'DOING'),
                           ('COMPLETED', 'DONE'), ('SCHEDULED', 'TODO'), ('CANCELLED', 'TODO');

INSERT INTO items (id, title, description, status, date, time, hidden, origin, created_by,
                   manual_fields, dedupe_key, created_at, updated_at)
SELECT id, title, description, (SELECT new FROM _status WHERE old = status), due_date, NULL,
       CASE WHEN status = 'CANCELLED' THEN 'CANCELLED' END, origin, created_by,
       REPLACE(manual_fields, '"due_date"', '"date"'), dedupe_key, created_at, updated_at
FROM tasks;

INSERT INTO items (id, title, description, status, date, time, hidden, origin, created_by,
                   manual_fields, dedupe_key, created_at, updated_at)
SELECT id + (SELECT n FROM _shift), title, description,
       (SELECT new FROM _status WHERE old = status), start_date, start_time,
       CASE WHEN status = 'CANCELLED' THEN 'CANCELLED' END, origin, created_by,
       REPLACE(REPLACE(manual_fields, '"start_date"', '"date"'), '"start_time"', '"time"'),
       dedupe_key, created_at, updated_at
FROM events;

INSERT INTO item_assignees (item_id, user_id, display_name)
SELECT task_id, user_id, display_name FROM task_assignees ORDER BY rowid;

-- 근거 메시지
CREATE TEMP TABLE _sources AS SELECT * FROM item_sources;
DROP TABLE item_sources;
CREATE TABLE item_sources (
    item_id    INTEGER NOT NULL,
    message_id TEXT NOT NULL,
    PRIMARY KEY (item_id, message_id)
);
CREATE INDEX idx_item_sources_msg ON item_sources (message_id);
INSERT INTO item_sources
SELECT item_id + CASE WHEN item_type = 'event' THEN (SELECT n FROM _shift) ELSE 0 END, message_id
FROM _sources;

-- 변경 기록. 취소는 상태가 아니라 숨김(hidden)으로 적는다.
CREATE TEMP TABLE _log AS SELECT * FROM change_log;
DROP TABLE change_log;
CREATE TABLE change_log (
    id          INTEGER PRIMARY KEY,
    item_id     INTEGER NOT NULL,
    action      TEXT NOT NULL,                -- create | update
    field       TEXT,                         -- title | date | time | assignees | department | status | hidden
    old_value   TEXT,
    new_value   TEXT,
    actor_type  TEXT NOT NULL CHECK (actor_type IN ('ai', 'user', 'system')),
    actor_id    TEXT NOT NULL,
    proposal_id INTEGER,
    at          TEXT NOT NULL
);
CREATE INDEX idx_change_log_item ON change_log (item_id, field);
INSERT INTO change_log
SELECT id,
       item_id + CASE WHEN item_type = 'event' THEN (SELECT n FROM _shift) ELSE 0 END,
       action,
       CASE
           WHEN field IN ('due_date', 'start_date') THEN 'date'
           WHEN field = 'start_time' THEN 'time'
           WHEN field = 'status' AND 'CANCELLED' IN (old_value, new_value) THEN 'hidden'
           ELSE field
       END,
       CASE
           WHEN field = 'status' AND old_value = 'CANCELLED' THEN 'CANCELLED'
           WHEN field = 'status' AND new_value = 'CANCELLED' THEN NULL
           WHEN field = 'status' THEN (SELECT new FROM _status WHERE old = old_value)
           ELSE old_value
       END,
       CASE
           WHEN field = 'status' AND new_value = 'CANCELLED' THEN 'CANCELLED'
           WHEN field = 'status' AND old_value = 'CANCELLED' THEN NULL
           WHEN field = 'status' THEN (SELECT new FROM _status WHERE old = new_value)
           ELSE new_value
       END,
       actor_type, actor_id, proposal_id, at
FROM _log;

-- 제안. 대상이 그사이 바뀌었는지는 version 대신 변경 기록 번호(base_log_id)로 판단한다.
CREATE TEMP TABLE _proposals AS SELECT * FROM proposals;
CREATE TEMP TABLE _proposal_sources AS SELECT * FROM proposal_sources;
DROP TABLE proposal_sources;
DROP TABLE proposals;
CREATE TABLE proposals (
    id             INTEGER PRIMARY KEY,
    kind           TEXT NOT NULL CHECK (kind IN ('create', 'update')),
    target_id      INTEGER,
    base_log_id    INTEGER NOT NULL DEFAULT 0,
    proposed       TEXT NOT NULL,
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
CREATE INDEX idx_proposals_status ON proposals (status);
CREATE TABLE proposal_sources (
    proposal_id INTEGER NOT NULL REFERENCES proposals (id),
    message_id  TEXT NOT NULL,
    PRIMARY KEY (proposal_id, message_id)
);
INSERT INTO proposals
SELECT p.id, p.kind,
       p.target_id + CASE WHEN p.item_type = 'event' THEN (SELECT n FROM _shift) ELSE 0 END,
       CASE
           WHEN p.target_version = (SELECT version FROM tasks WHERE id = p.target_id)
                AND p.item_type = 'task'
             OR p.target_version = (SELECT version FROM events WHERE id = p.target_id)
                AND p.item_type = 'event'
           THEN COALESCE((SELECT MAX(id) FROM change_log), 0)
           ELSE 0
       END,
       (SELECT COALESCE(json_group_object(k, json(v)), '{}') FROM (
           SELECT CASE
                      WHEN key IN ('due_date', 'start_date') THEN 'date'
                      WHEN key = 'start_time' THEN 'time'
                      WHEN key = 'status' AND value = 'CANCELLED' THEN 'hidden'
                      ELSE key
                  END AS k,
                  CASE
                      WHEN key = 'status' AND value != 'CANCELLED'
                          THEN json_quote((SELECT new FROM _status WHERE old = value))
                      WHEN type IN ('array', 'object') THEN value
                      ELSE json_quote(value)
                  END AS v
           FROM json_each(p.proposed)
           WHERE key != 'description'
       )),
       p.reason, p.status, p.dedupe_key, p.created_at, p.decided_at, p.decided_by, p.result_note,
       p.result_item_id + CASE WHEN p.item_type = 'event' THEN (SELECT n FROM _shift) ELSE 0 END
FROM _proposals p;
INSERT INTO proposal_sources SELECT * FROM _proposal_sources;

-- 반영하지 못한 예전 형식의 AI 응답은 버린다. 그 메시지는 분석 대기로 남아 있어 다시 분석된다.
DELETE FROM analysis_results WHERE applied = 0;

DROP TABLE task_assignees;
DROP TABLE tasks;
DROP TABLE events;

-- 담당자가 비어 있는 열린 일정은 원본 메시지로 한 번 채운다.
INSERT INTO app_meta (key, value)
SELECT 'fill_pending', json_group_array(id) FROM items i
WHERE hidden IS NULL AND status != 'DONE' AND INSTR(manual_fields, '"assignees"') = 0
  AND NOT EXISTS (SELECT 1 FROM item_assignees a WHERE a.item_id = i.id)
  AND EXISTS (SELECT 1 FROM item_sources s WHERE s.item_id = i.id);

DROP TABLE _shift;
DROP TABLE _status;
DROP TABLE _sources;
DROP TABLE _log;
DROP TABLE _proposals;
DROP TABLE _proposal_sources;
