"""SQLite 连接、事务、建表初始化与附件存储。

命令行：
    python -m app.db init [--seed]   # 建表；--seed 同时写入本地演示数据（仅开发环境）
    python -m app.db seed            # 写入/追加演示数据（仅开发环境）
    python -m app.db reset           # 清空重建并写入演示数据（仅开发环境）
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import config

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

_TABLES_IN_DROP_ORDER = [
    "notifications", "event_files", "events", "task_helpers", "tasks",
    "files", "task_types", "roles", "memberships", "users", "departments",
]


def get_conn() -> sqlite3.Connection:
    """每次请求一个连接；autocommit 模式，写事务统一用 tx() 显式开启。"""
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


def init_db() -> None:
    """按 schema.sql 建表（幂等）。"""
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    conn = get_conn()
    try:
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        conn.execute("PRAGMA journal_mode = WAL")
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
        print(f"数据库表初始化完成：{config.DB_PATH}")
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
    return 0


if __name__ == "__main__":
    sys.exit(_main())
