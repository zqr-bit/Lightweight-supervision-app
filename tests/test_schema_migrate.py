"""旧库迁移：清洗脏数据后补齐外键与 CHECK，兼容已有库。"""

from __future__ import annotations

import sqlite3

from app import config, db


OLD_SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE departments (
    dept_id INTEGER PRIMARY KEY, parent_id INTEGER, name TEXT NOT NULL,
    sort INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE users (
    userid TEXT PRIMARY KEY, name TEXT NOT NULL, position TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE memberships (
    userid TEXT NOT NULL REFERENCES users(userid),
    dept_id INTEGER NOT NULL REFERENCES departments(dept_id),
    is_leader INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (userid, dept_id)
);
CREATE TABLE roles (
    userid TEXT NOT NULL REFERENCES users(userid),
    role TEXT NOT NULL, scope_dept_id INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (userid, role, scope_dept_id)
);
CREATE TABLE task_types (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,
    reminder_json TEXT NOT NULL DEFAULT '{}', active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE files (
    id INTEGER PRIMARY KEY AUTOINCREMENT, storage_key TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL, uploader_id TEXT NOT NULL REFERENCES users(userid),
    purpose TEXT NOT NULL, task_id INTEGER, size INTEGER NOT NULL DEFAULT 0,
    content_type TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
);
CREATE TABLE tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '', type_id INTEGER NOT NULL REFERENCES task_types(id),
    source TEXT NOT NULL DEFAULT '', source_file_id INTEGER REFERENCES files(id),
    occurred_on TEXT NOT NULL, due_on TEXT NOT NULL,
    owner_dept_id INTEGER NOT NULL REFERENCES departments(dept_id),
    reviewer_id TEXT NOT NULL REFERENCES users(userid),
    assignee_id TEXT REFERENCES users(userid),
    stage TEXT NOT NULL, created_by TEXT NOT NULL REFERENCES users(userid),
    created_at TEXT NOT NULL, closed_at TEXT, version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE task_helpers (
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    dept_id INTEGER NOT NULL REFERENCES departments(dept_id),
    PRIMARY KEY (task_id, dept_id)
);
CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    action TEXT NOT NULL, actor_id TEXT NOT NULL REFERENCES users(userid),
    note TEXT NOT NULL DEFAULT '', from_stage TEXT, to_stage TEXT, created_at TEXT NOT NULL
);
CREATE TABLE event_files (
    event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    file_id INTEGER NOT NULL REFERENCES files(id), PRIMARY KEY (event_id, file_id)
);
CREATE TABLE notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER REFERENCES tasks(id) ON DELETE CASCADE,
    recipient_id TEXT NOT NULL REFERENCES users(userid), kind TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '', link TEXT NOT NULL DEFAULT '',
    dedup_key TEXT NOT NULL UNIQUE, status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0, next_try_at TEXT, sent_at TEXT,
    last_error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
);
"""


def test_migrate_legacy_db_cleans_and_adds_constraints(tmp_path, monkeypatch):
    legacy = tmp_path / "legacy.db"
    monkeypatch.setattr(config, "DB_PATH", legacy)
    conn = sqlite3.connect(str(legacy))
    conn.row_factory = sqlite3.Row
    conn.executescript(OLD_SCHEMA)
    conn.execute("INSERT INTO departments (dept_id, parent_id, name) VALUES (1, NULL, '公司')")
    conn.execute("INSERT INTO departments (dept_id, parent_id, name) VALUES (11, 99, '工程')")  # 悬空上级
    conn.execute("INSERT INTO users (userid, name) VALUES ('zhangwei', '张伟')")
    conn.execute("INSERT INTO users (userid, name) VALUES ('liqiang', '李强')")
    conn.execute("INSERT INTO task_types (id, name) VALUES (1, '周度')")
    conn.execute(
        """INSERT INTO tasks (code, title, type_id, occurred_on, due_on, owner_dept_id, reviewer_id,
                              stage, created_by, created_at, closed_at)
           VALUES ('DB-1', '日期颠倒', 1, '2026-11-10', '2026-11-01', 11, 'liqiang',
                   'pending_assign', 'zhangwei', '2026-11-10T09:00:00+08:00', NULL)"""
    )
    conn.execute(
        """INSERT INTO tasks (code, title, type_id, occurred_on, due_on, owner_dept_id, reviewer_id,
                              assignee_id, stage, created_by, created_at, closed_at)
           VALUES ('DB-2', '关闭缺时间', 1, '2026-11-10', '2026-11-20', 11, 'liqiang',
                   'liqiang', 'closed', 'zhangwei', '2026-11-10T09:00:00+08:00', NULL)"""
    )
    conn.execute(
        """INSERT INTO files (storage_key, name, uploader_id, purpose, task_id, created_at)
           VALUES ('a.txt', '纪要.txt', 'zhangwei', 'minutes', 999, '2026-11-10T09:00:00+08:00')"""
    )
    conn.execute(
        """INSERT INTO files (storage_key, name, uploader_id, purpose, task_id, created_at)
           VALUES ('b.txt', '证明.txt', 'liqiang', 'proof', NULL, '2026-11-10T09:00:00+08:00')"""
    )
    conn.commit()
    conn.close()

    db.init_db()
    conn = db.get_conn()
    try:
        parent = conn.execute("SELECT parent_id FROM departments WHERE dept_id = 11").fetchone()
        assert parent["parent_id"] is None
        row = conn.execute("SELECT due_on, occurred_on FROM tasks WHERE code = 'DB-1'").fetchone()
        assert row["due_on"] >= row["occurred_on"]
        closed = conn.execute("SELECT closed_at FROM tasks WHERE code = 'DB-2'").fetchone()
        assert closed["closed_at"]
        dangling = conn.execute("SELECT task_id FROM files WHERE storage_key = 'a.txt'").fetchone()
        assert dangling["task_id"] is None
        proof = conn.execute("SELECT COUNT(*) AS c FROM files WHERE purpose = 'proof'").fetchone()
        assert proof["c"] == 0
        files_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='files'").fetchone()["sql"]
        assert "REFERENCES tasks" in files_sql
        tasks_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='tasks'").fetchone()["sql"]
        assert "cancelled" in tasks_sql and "due_on >= occurred_on" in tasks_sql
        # 约束生效：截止早于产生时间应被拒绝
        try:
            conn.execute(
                """INSERT INTO tasks (code, title, type_id, occurred_on, due_on, owner_dept_id, reviewer_id,
                                      stage, created_by, created_at)
                   VALUES ('DB-X', '坏日期', 1, '2026-11-10', '2026-11-01', 11, 'liqiang',
                           'pending_assign', 'zhangwei', '2026-11-10T09:00:00+08:00')"""
            )
            conn.commit()
            raised = False
        except sqlite3.IntegrityError:
            raised = True
        assert raised
    finally:
        conn.close()
