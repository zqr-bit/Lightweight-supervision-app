-- 金开新能 · 经营督办 数据结构（SQLite）
-- 字段口径见《经营督办轻量级应用开发方案》第 3 节；额外列用于页面展示与消息内容，均不改变核心字段语义。

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS departments (
    dept_id     INTEGER PRIMARY KEY,
    parent_id   INTEGER REFERENCES departments(dept_id),
    name        TEXT NOT NULL,
    sort        INTEGER NOT NULL DEFAULT 0,
    active      INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS users (
    userid      TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    position    TEXT NOT NULL DEFAULT '',
    active      INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS memberships (
    userid      TEXT NOT NULL REFERENCES users(userid),
    dept_id     INTEGER NOT NULL REFERENCES departments(dept_id),
    is_leader   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (userid, dept_id)
);

-- 角色：admin=战略经营部管理员，exec=高管，reviewer=指定审核人（负责人缺失/多人时由管理员指定）
-- scope_dept_id：0 表示全公司/不限部门；reviewer 必填具体部门；exec 可为 0 或具体主办部门
CREATE TABLE IF NOT EXISTS roles (
    userid          TEXT NOT NULL REFERENCES users(userid),
    role            TEXT NOT NULL CHECK (role IN ('admin', 'exec', 'reviewer')),
    scope_dept_id   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (userid, role, scope_dept_id)
);

-- 组织与权限设置（键值）：strategy_dept_id=战略经营部（该部门负责人以外的成员可建单派发）；
-- exec_dept_id=高管部门（该部门成员只读全公司，留空表示未指定）。
CREATE TABLE IF NOT EXISTS app_settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS task_types (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL UNIQUE,
    reminder_json   TEXT NOT NULL DEFAULT '{}',
    active          INTEGER NOT NULL DEFAULT 1
);

-- 附件：purpose = minutes（来源纪要）| proof（闭环证明）
-- 纪要在建单前可不绑事项；证明附件必须带 task_id
CREATE TABLE IF NOT EXISTS files (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    storage_key     TEXT NOT NULL UNIQUE,
    name            TEXT NOT NULL,
    uploader_id     TEXT NOT NULL REFERENCES users(userid),
    purpose         TEXT NOT NULL CHECK (purpose IN ('minutes', 'proof')),
    task_id         INTEGER REFERENCES tasks(id),
    size            INTEGER NOT NULL DEFAULT 0,
    content_type    TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    CHECK (purpose = 'minutes' OR task_id IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS tasks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT NOT NULL UNIQUE,
    title           TEXT NOT NULL,
    description     TEXT NOT NULL DEFAULT '',
    type_id         INTEGER NOT NULL REFERENCES task_types(id),
    source          TEXT NOT NULL DEFAULT '',
    source_file_id  INTEGER REFERENCES files(id),
    occurred_on     TEXT NOT NULL,
    due_on          TEXT NOT NULL,
    owner_dept_id   INTEGER NOT NULL REFERENCES departments(dept_id),
    reviewer_id     TEXT NOT NULL REFERENCES users(userid),
    assignee_id     TEXT REFERENCES users(userid),
    stage           TEXT NOT NULL CHECK (stage IN (
                        'pending_assign', 'working', 'progress_review',
                        'dept_review', 'final_review', 'closed', 'cancelled')),
    created_by      TEXT NOT NULL REFERENCES users(userid),
    created_at      TEXT NOT NULL,
    closed_at       TEXT,
    version         INTEGER NOT NULL DEFAULT 1,
    CHECK (due_on >= occurred_on),
    CHECK (
        (stage = 'closed' AND closed_at IS NOT NULL) OR
        (stage <> 'closed' AND closed_at IS NULL)
    ),
    CHECK (stage IN ('pending_assign', 'cancelled', 'closed') OR assignee_id IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS task_helpers (
    task_id         INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    dept_id         INTEGER NOT NULL REFERENCES departments(dept_id),
    PRIMARY KEY (task_id, dept_id)
);

CREATE TABLE IF NOT EXISTS events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    action          TEXT NOT NULL,
    actor_id        TEXT NOT NULL REFERENCES users(userid),
    note            TEXT NOT NULL DEFAULT '',
    from_stage      TEXT,
    to_stage        TEXT,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_files (
    event_id        INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    file_id         INTEGER NOT NULL REFERENCES files(id),
    PRIMARY KEY (event_id, file_id)
);

-- 待发消息（事务性发件箱）：status = pending | sent | failed | cancelled
-- last_error 为 "mock" 表示本地模拟发送，日志见 data/message_log.jsonl
CREATE TABLE IF NOT EXISTS notifications (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         INTEGER REFERENCES tasks(id) ON DELETE CASCADE,
    recipient_id    TEXT NOT NULL REFERENCES users(userid),
    kind            TEXT NOT NULL,
    content         TEXT NOT NULL DEFAULT '',
    link            TEXT NOT NULL DEFAULT '',
    dedup_key       TEXT NOT NULL UNIQUE,
    status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'sent', 'failed', 'cancelled')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_try_at     TEXT,
    sent_at         TEXT,
    last_error      TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_stage ON tasks(stage);
CREATE INDEX IF NOT EXISTS idx_tasks_due ON tasks(due_on);
CREATE INDEX IF NOT EXISTS idx_tasks_owner ON tasks(owner_dept_id);
CREATE INDEX IF NOT EXISTS idx_tasks_assignee ON tasks(assignee_id);
CREATE INDEX IF NOT EXISTS idx_tasks_reviewer ON tasks(reviewer_id);
CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id, id);
CREATE INDEX IF NOT EXISTS idx_notifications_task ON notifications(task_id);
CREATE INDEX IF NOT EXISTS idx_notifications_status ON notifications(status, next_try_at);
CREATE INDEX IF NOT EXISTS idx_files_task ON files(task_id);
CREATE INDEX IF NOT EXISTS idx_memberships_dept ON memberships(dept_id);

-- Current round only. Decisions and names remain in the event log.
CREATE TABLE IF NOT EXISTS task_signers (
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    userid TEXT NOT NULL REFERENCES users(userid),
    dept_id INTEGER NOT NULL REFERENCES departments(dept_id),
    requested_by TEXT NOT NULL REFERENCES users(userid),
    mode TEXT NOT NULL CHECK (mode IN ('add_sign','countersign')),
    approved INTEGER NOT NULL DEFAULT 0 CHECK (approved IN (0,1)),
    PRIMARY KEY(task_id,userid)
);
CREATE INDEX IF NOT EXISTS idx_signer_pending ON task_signers(userid,approved);

CREATE TABLE IF NOT EXISTS reviewer_holds (
    task_id INTEGER PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS dispatch_receipts (
    userid TEXT NOT NULL, request_id TEXT NOT NULL, digest TEXT NOT NULL, result_json TEXT NOT NULL,
    PRIMARY KEY(userid, request_id)
);
CREATE TABLE IF NOT EXISTS editor_drafts (
    userid TEXT NOT NULL, draft_key TEXT NOT NULL, body TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY(userid, draft_key)
);
-- The previous state is valid until changed_at. Keep historical ownership even after transfers.
CREATE TABLE IF NOT EXISTS task_history (
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    version INTEGER NOT NULL, changed_at TEXT NOT NULL,
    title TEXT NOT NULL, description TEXT, type_id INTEGER NOT NULL, source TEXT,
    occurred_on TEXT NOT NULL, due_on TEXT NOT NULL, owner_dept_id INTEGER NOT NULL,
    reviewer_id TEXT NOT NULL, assignee_id TEXT, stage TEXT NOT NULL, closed_at TEXT,
    PRIMARY KEY(task_id, version)
);
CREATE INDEX IF NOT EXISTS idx_task_history_time ON task_history(task_id, changed_at);

-- A substantive change starts a new assignment. Event IDs distinguish same-second edits.
CREATE TABLE IF NOT EXISTS task_rounds (
    event_id INTEGER PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    changed_at TEXT NOT NULL,
    old_title TEXT NOT NULL,
    change_note TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_task_rounds ON task_rounds(task_id,event_id);
CREATE TABLE IF NOT EXISTS proof_rounds (
    file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
    event_id INTEGER NOT NULL REFERENCES task_rounds(event_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS md_units (
    code TEXT PRIMARY KEY, name TEXT NOT NULL, parent_code TEXT NOT NULL, is_company TEXT NOT NULL,
    head_code TEXT, head_status TEXT NOT NULL, executive_code TEXT, executive_status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS md_staff (
    employee_code TEXT PRIMARY KEY, wecom_id TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
    unit_code TEXT NOT NULL REFERENCES md_units(code)
);

CREATE TABLE IF NOT EXISTS md_pairs (
    stock TEXT PRIMARY KEY REFERENCES md_units(code),
    tech TEXT NOT NULL UNIQUE REFERENCES md_units(code),
    label TEXT NOT NULL, stock_at BIGINT, tech_at BIGINT,
    head_code TEXT, head_status TEXT NOT NULL,
    executive_code TEXT, executive_status TEXT NOT NULL,
    CHECK (stock <> tech)
);

CREATE TABLE IF NOT EXISTS task_schedules (
    task_id INTEGER PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    rule_json TEXT NOT NULL, source TEXT NOT NULL, effective_at TEXT NOT NULL, anchor_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS report_periods (
    event_id INTEGER PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE,
    period_label TEXT NOT NULL
);

-- Isolated single-use WeCom verification. No foreign key to business tasks.
CREATE TABLE IF NOT EXISTS pilot_runs (
    id TEXT PRIMARY KEY, started_by TEXT NOT NULL, creator TEXT NOT NULL,
    lead TEXT NOT NULL, worker TEXT NOT NULL, started_at TEXT NOT NULL,
    expires TEXT NOT NULL, due_on TEXT NOT NULL, before_json TEXT NOT NULL,
    dispatched TEXT, lead_sent TEXT, assigned TEXT, worker_sent TEXT,
    attempts INTEGER NOT NULL DEFAULT 0, retry_at TEXT, closed_at TEXT,
    reason TEXT, after_json TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS pilot_single ON pilot_runs ((1)) WHERE closed_at IS NULL;

CREATE TABLE IF NOT EXISTS digital_routes (
    task_id INTEGER PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    office_id INTEGER NOT NULL REFERENCES departments(dept_id),
    routed_at TEXT
);
