"""PostgreSQL / SQLite 连接、事务、建表初始化与附件存储。

命令行：
    python -m app.db init [--seed]   # 建表；--seed 同时写入本地演示数据（仅开发环境）
    python -m app.db seed            # 写入/追加演示数据（仅开发环境）
    python -m app.db reset           # 清空重建并写入演示数据（仅开发环境）
    python -m app.db grant-admin UID # 授予成员管理员角色（生产首次部署引导首位管理员）
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import config, rounds

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
SCHEMA_VERSION = 1


class Rehearsal(sqlite3.Connection):
    """Always ephemeral, never bound to the application database."""
    def __init__(self):
        super().__init__(":memory:", isolation_level=None)
        self.row_factory = sqlite3.Row
        self.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))


_TABLES_IN_DROP_ORDER = [
    "digital_routes", "pilot_runs", "md_pairs", "md_staff", "md_units",
    "report_periods", "task_schedules", "proof_rounds", "task_rounds", "dispatch_receipts", "editor_drafts", "task_history",
    "reviewer_holds", "task_signers", "notifications", "event_files", "events", "task_helpers", "tasks",
    "files", "task_types", "app_settings", "roles", "memberships", "users", "departments",
]

_INDEX_SQL = [
    "CREATE INDEX IF NOT EXISTS idx_tasks_stage ON tasks(stage)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_due ON tasks(due_on)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_owner ON tasks(owner_dept_id)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_assignee ON tasks(assignee_id)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_reviewer ON tasks(reviewer_id)",
    "CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_notifications_task ON notifications(task_id)",
    "CREATE INDEX IF NOT EXISTS idx_notifications_status ON notifications(status, next_try_at)",
    "CREATE INDEX IF NOT EXISTS idx_files_task ON files(task_id)",
    "CREATE INDEX IF NOT EXISTS idx_memberships_dept ON memberships(dept_id)",
]


def get_conn():
    """每次请求一个连接；autocommit 模式，写事务统一用 tx() 显式开启。"""
    if config.DB_BACKEND == "postgresql":
        from .postgres import Connection
        return Connection()
    if config.DB_BACKEND != "sqlite" or config.APP_ENV == "prod":
        raise RuntimeError("Invalid database backend")
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False：FastAPI 的同步依赖与 async 路由可能运行在不同线程，
    # 每个请求仍是独立连接，写操作统一通过 BEGIN IMMEDIATE 串行化。
    conn = sqlite3.connect(str(config.DB_PATH), timeout=20, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def tx(conn: sqlite3.Connection, immediate: bool = True):
    """写事务：默认 BEGIN IMMEDIATE，串行化少量并发写入。"""
    if config.DB_BACKEND == "postgresql" and not isinstance(conn, Rehearsal):
        with conn.raw.transaction():
            if immediate:
                # Serialize numbering and stage transitions across workers.
                conn.execute("SELECT pg_advisory_xact_lock(18081001)")
            yield conn
        return
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def row_to_dict(row) -> dict | None:
    return dict(row) if row is not None else None


def rows_to_dicts(rows) -> list[dict]:
    return [dict(r) for r in rows]


def _table_sql(conn: sqlite3.Connection, name: str) -> str:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return (row["sql"] or "") if row else ""


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone())


def _cleanup_legacy_rows(conn: sqlite3.Connection) -> None:
    """清洗旧库脏数据，便于随后加上外键与 CHECK。"""
    if _table_exists(conn, "departments"):
        conn.execute(
            """UPDATE departments SET parent_id = NULL
               WHERE parent_id IS NOT NULL
                 AND parent_id NOT IN (SELECT dept_id FROM departments)"""
        )
    if _table_exists(conn, "tasks"):
        conn.execute("UPDATE tasks SET due_on = occurred_on WHERE due_on < occurred_on")
        conn.execute(
            """UPDATE tasks SET closed_at = COALESCE(
                   (SELECT e.created_at FROM events e
                    WHERE e.task_id = tasks.id AND e.action = 'approve_final'
                    ORDER BY e.id DESC LIMIT 1),
                   created_at)
               WHERE stage = 'closed' AND (closed_at IS NULL OR closed_at = '')"""
        )
        conn.execute("UPDATE tasks SET closed_at = NULL WHERE stage != 'closed' AND closed_at IS NOT NULL")
        conn.execute(
            """UPDATE tasks SET stage = 'pending_assign'
               WHERE assignee_id IS NULL AND stage NOT IN ('pending_assign', 'cancelled', 'closed')"""
        )
    if _table_exists(conn, "files"):
        # 证明附件若缺 task_id，尽量从办理记录回填
        if _table_exists(conn, "event_files") and _table_exists(conn, "events"):
            conn.execute(
                """UPDATE files SET task_id = (
                       SELECT e.task_id FROM event_files ef
                       JOIN events e ON e.id = ef.event_id
                       WHERE ef.file_id = files.id LIMIT 1)
                   WHERE purpose = 'proof' AND task_id IS NULL"""
            )
        conn.execute(
            """UPDATE files SET task_id = NULL
               WHERE task_id IS NOT NULL
                 AND task_id NOT IN (SELECT id FROM tasks)"""
        )
        conn.execute("DELETE FROM files WHERE purpose = 'proof' AND task_id IS NULL")


def _rebuild_table(conn: sqlite3.Connection, name: str, create_sql: str, columns: list[str]) -> None:
    tmp = f"{name}__migrating"
    conn.execute(f"DROP TABLE IF EXISTS {tmp}")
    rewritten = create_sql.replace(f"CREATE TABLE IF NOT EXISTS {name}", f"CREATE TABLE {tmp}", 1)
    if rewritten == create_sql:
        rewritten = create_sql.replace(f"CREATE TABLE {name} (", f"CREATE TABLE {tmp} (", 1)
    conn.execute(rewritten)
    col_sql = ", ".join(columns)
    conn.execute(f"INSERT INTO {tmp} ({col_sql}) SELECT {col_sql} FROM {name}")
    conn.execute(f"DROP TABLE {name}")
    conn.execute(f"ALTER TABLE {tmp} RENAME TO {name}")


def _schema_needs_rebuild(conn: sqlite3.Connection) -> bool:
    files_sql = _table_sql(conn, "files")
    dept_sql = _table_sql(conn, "departments")
    tasks_sql = _table_sql(conn, "tasks")
    if not files_sql or not dept_sql or not tasks_sql:
        return False
    files_ok = "REFERENCES tasks" in files_sql and "purpose = 'minutes' OR task_id IS NOT NULL" in files_sql
    dept_ok = "REFERENCES departments" in dept_sql
    tasks_ok = (
        "cancelled" in tasks_sql
        and "due_on >= occurred_on" in tasks_sql
        and "closed_at IS NOT NULL" in tasks_sql
    )
    return not (files_ok and dept_ok and tasks_ok)


def migrate_db(conn: sqlite3.Connection | None = None) -> None:
    """把旧库升级到当前约束；新库在 schema.sql 建表后也会走到这里（幂等）。"""
    if config.DB_BACKEND != "sqlite":
        raise RuntimeError("SQLite migration only")
    own = conn is None
    if own:
        conn = get_conn()
    try:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version >= SCHEMA_VERSION and not _schema_needs_rebuild(conn):
            return
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            # 整个迁移放在一个事务里：SQLite 的 DDL 可回滚，中途失败不会把旧库留在半迁移状态，
            # 升级失败回滚旧版本时代码仍能打开原库。
            conn.execute("BEGIN IMMEDIATE")
            try:
                _cleanup_legacy_rows(conn)
                if _schema_needs_rebuild(conn):
                    schema_text = SCHEMA_PATH.read_text(encoding="utf-8")
                    creates = {}
                    for stmt in schema_text.split(";"):
                        lines = [ln for ln in stmt.splitlines() if not ln.strip().startswith("--")]
                        text = "\n".join(lines).strip()
                        if text.upper().startswith("CREATE TABLE"):
                            parts = text.replace("IF NOT EXISTS", "").split()
                            table = parts[2]
                            creates[table] = text
                    if "departments" in creates:
                        _rebuild_table(
                            conn, "departments", creates["departments"],
                            ["dept_id", "parent_id", "name", "sort", "active"],
                        )
                    if "tasks" in creates:
                        _rebuild_table(
                            conn, "tasks", creates["tasks"],
                            ["id", "code", "title", "description", "type_id", "source", "source_file_id",
                             "occurred_on", "due_on", "owner_dept_id", "reviewer_id", "assignee_id",
                             "stage", "created_by", "created_at", "closed_at", "version"],
                        )
                    if "files" in creates:
                        _rebuild_table(
                            conn, "files", creates["files"],
                            ["id", "storage_key", "name", "uploader_id", "purpose", "task_id",
                             "size", "content_type", "created_at"],
                        )
                    for sql in _INDEX_SQL:
                        conn.execute(sql)
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.execute("PRAGMA foreign_keys = ON")
        fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_issues:
            raise RuntimeError(f"数据库迁移后仍存在外键问题：{fk_issues[:5]}")
    finally:
        if own:
            conn.close()


def _upgrade_reporting(conn):
    from . import schedules
    rounds.upgrade(conn)
    schedules.upgrade(conn)


def _upgrade_annual_policy(conn):
    # Only infer the original built-in name once. Later edits keep the stored policy.
    if conn.execute("SELECT 1 FROM app_settings WHERE key = 'annual_policy_v1'").fetchone():
        return
    for row in conn.execute("SELECT id,reminder_json FROM task_types WHERE name='年度专项'").fetchall():
        rule = json.loads(row["reminder_json"])
        rule.setdefault("annual_followup", True)
        conn.execute("UPDATE task_types SET reminder_json=? WHERE id=?", (json.dumps(rule),row["id"]))
    conn.execute("INSERT INTO app_settings (key,value) VALUES ('annual_policy_v1','1')")


def init_db() -> None:
    """按 schema.sql 建表（幂等），并对已有库执行兼容迁移。"""
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    conn = get_conn()
    try:
        if config.DB_BACKEND == "postgresql":
            with tx(conn):
                conn.raw.execute(SCHEMA_PATH.with_name("postgres.sql").read_text(encoding="utf-8"))
                if not config.DEV_MODE and not conn.execute("SELECT 1 FROM task_types LIMIT 1").fetchone():
                    from .seed import TASK_TYPES
                    for name, rule in TASK_TYPES:
                        conn.execute("INSERT INTO task_types (name, reminder_json, active) VALUES (?, ?, 1)",
                                     (name, json.dumps(rule, ensure_ascii=False)))
                _upgrade_annual_policy(conn)
                _upgrade_reporting(conn)
            return
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        conn.execute("PRAGMA journal_mode = WAL")
        migrate_db(conn)
        with tx(conn):
            _upgrade_annual_policy(conn)
            _upgrade_reporting(conn)
    finally:
        conn.close()


def _clear_uploads() -> None:
    if config.UPLOAD_DIR.exists():
        for child in config.UPLOAD_DIR.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                try:
                    child.unlink()
                except OSError:
                    pass
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


def reset_db(seed_base: bool = True, seed_demo: bool = False) -> None:
    """清空全部表与附件，重新建表；可按需写入基础组织或演示数据。"""
    if not config.DEV_MODE or config.APP_ENV == "prod":
        raise RuntimeError("Production reset forbidden")
    if config.DB_BACKEND == "postgresql":
        if config.PG_TEST is None:
            raise RuntimeError("Temporary cluster required")
        init_db()
        conn = get_conn()
        try:
            with tx(conn):
                conn.execute("TRUNCATE " + ", ".join(_TABLES_IN_DROP_ORDER) + " RESTART IDENTITY")
        finally:
            conn.close()
    else:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        conn = get_conn()
        try:
            conn.execute("PRAGMA foreign_keys = OFF")
            with tx(conn):
                for table in _TABLES_IN_DROP_ORDER:
                    conn.execute(f"DROP TABLE IF EXISTS {table}")
                try:
                    conn.execute("DELETE FROM sqlite_sequence")
                except sqlite3.OperationalError:
                    pass
            conn.execute("PRAGMA foreign_keys = ON")
        finally:
            conn.close()
    _clear_uploads()
    for p in (config.MESSAGE_LOG_PATH,):
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass
    init_db()
    from . import seed

    conn = get_conn()
    try:
        if seed_demo:
            seed.seed_demo(conn)
        elif seed_base:
            seed.seed_base(conn)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 私有附件存储：实际文件放 data/uploads，数据库只存 storage_key 与原始文件名
# ---------------------------------------------------------------------------

def new_storage_key(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext not in config.ALLOWED_UPLOAD_EXTS:
        ext = ".bin"
    return f"{uuid.uuid4().hex}{ext}"


def save_upload_bytes(content: bytes, filename: str) -> str:
    key = new_storage_key(filename)
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    (config.UPLOAD_DIR / key).write_bytes(content)
    return key


def stored_file_path(storage_key: str) -> Path | None:
    """只允许解析 uploads 目录下的文件，防止路径穿越。"""
    if not storage_key or Path(storage_key).name != storage_key:
        return None
    path = (config.UPLOAD_DIR / storage_key).resolve()
    root = config.UPLOAD_DIR.resolve()
    if root not in path.parents and path != root:
        return None
    return path if path.is_file() else None


def counts(conn: sqlite3.Connection) -> dict:
    tables = [
        "departments", "users", "memberships", "roles", "task_types",
        "tasks", "events", "files", "notifications",
    ]
    return {t: conn.execute(f"SELECT COUNT(*) AS c FROM {t}").fetchone()["c"] for t in tables}


def _main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.db", description="经营督办数据库初始化")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_init = sub.add_parser("init", help="建表（幂等）")
    p_init.add_argument("--seed", action="store_true", help="同时写入本地演示数据（仅开发环境）")
    sub.add_parser("seed", help="写入演示数据（仅开发环境）")
    sub.add_parser("reset", help="清空并重建 + 演示数据（仅开发环境）")
    p_grant = sub.add_parser("grant-admin", help="授予成员管理员角色（生产首次部署引导首位管理员）")
    p_grant.add_argument("userid", help="成员 userid（需先同步通讯录或已有成员记录）")
    args = parser.parse_args(argv)

    if args.cmd == "init":
        init_db()
        if args.seed:
            if not config.DEV_MODE:
                print("生产环境（APP_ENV=prod）禁止写入演示数据，已仅完成建表。")
                return 1
            from . import seed
            conn = get_conn()
            try:
                seed.seed_demo(conn)
                print("数据库初始化完成（含演示数据）：", counts(conn))
            finally:
                conn.close()
            return 0
        print(f"数据库表初始化完成：{config.DB_PATH if config.DB_BACKEND == 'sqlite' else 'duban_db'}")
        return 0

    if args.cmd == "seed":
        if not config.DEV_MODE:
            print("生产环境（APP_ENV=prod）禁止写入演示数据。")
            return 1
        init_db()
        from . import seed
        conn = get_conn()
        try:
            seed.seed_demo(conn)
            print("演示数据写入完成：", counts(conn))
        finally:
            conn.close()
        return 0

    if args.cmd == "reset":
        if not config.DEV_MODE:
            print("生产环境（APP_ENV=prod）禁止重置演示数据。")
            return 1
        reset_db(seed_base=True, seed_demo=True)
        conn = get_conn()
        try:
            print("数据库已重置并写入演示数据：", counts(conn))
        finally:
            conn.close()
        return 0

    if args.cmd == "grant-admin":
        init_db()
        conn = get_conn()
        try:
            user = conn.execute(
                "SELECT userid, name, active FROM users WHERE userid = ?", (args.userid,)
            ).fetchone()
            if not user:
                print(f"成员不存在: {args.userid}（请先同步通讯录，例如 python -m app.jobs sync-org）", file=sys.stderr)
                return 1
            if not user["active"]:
                print(f"成员已停用，无法授权: {args.userid}", file=sys.stderr)
                return 1
            conn.execute(
                "INSERT OR IGNORE INTO roles (userid, role, scope_dept_id) VALUES (?, 'admin', 0)",
                (args.userid,),
            )
            print(f"已授予管理员角色: {user['name']}（{user['userid']}）")
            return 0
        finally:
            conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(_main())
