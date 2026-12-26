"""公共测试夹具：临时数据目录、独立 SQLite、TestClient 与登录辅助。

每个用例运行前都会把数据库重置为“基础组织 + 4 类事项类型 + 默认角色”（不含演示事项），
因此用例之间互不影响。需要演示数据的用例请显式使用 ``demo_db``。
"""

from __future__ import annotations

import sys
import os
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import config, db  # noqa: E402
from app.timeutil import TZ  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def isolated_env(tmp_path_factory):
    """把数据库、附件、消息日志全部指向临时目录，避免污染 data/ 下的本地数据。"""
    root = tmp_path_factory.mktemp("db-test")
    keys = [
        "DB_BACKEND", "PG_TEST", "DATA_DIR", "DB_PATH", "UPLOAD_DIR", "MESSAGE_LOG_PATH", "APP_ENV", "DEV_MODE",
        "SECRET_KEY", "BASE_URL", "WECOM_CORP_ID", "WECOM_AGENT_ID", "WECOM_SECRET",
        "WECOM_CONTACT_SECRET", "MAX_UPLOAD_BYTES", "ALLOWED_UPLOAD_EXTS",
    ]
    saved = {k: getattr(config, k) for k in keys}
    config.DATA_DIR = root
    config.DB_PATH = root / "app.db"
    config.UPLOAD_DIR = root / "uploads"
    config.MESSAGE_LOG_PATH = root / "message_log.jsonl"
    config.APP_ENV = "dev"
    config.DEV_MODE = True
    config.SECRET_KEY = "unit-test-secret-key"
    config.BASE_URL = "http://testserver"
    config.WECOM_CORP_ID = ""
    config.WECOM_AGENT_ID = ""
    config.WECOM_SECRET = ""
    config.WECOM_CONTACT_SECRET = ""
    config.MAX_UPLOAD_BYTES = 20 * 1024 * 1024
    config.ALLOWED_UPLOAD_EXTS = set(saved["ALLOWED_UPLOAD_EXTS"])
    config.DB_BACKEND = "sqlite"
    config.PG_TEST = None
    if os.getenv("DUBAN_TEST_PG") == "1":
        from pg_fixture import cluster
        with cluster(root) as opts:
            config.PG_TEST = opts
            yield root
    else:
        yield root
    for k, v in saved.items():
        setattr(config, k, v)


@pytest.fixture(autouse=True)
def fresh_db(isolated_env, request, monkeypatch):
    """每个用例前重置为基础数据（无演示事项）。"""
    if config.PG_TEST and request.module.__name__.split(".")[-1] != "test_schema_migrate":
        monkeypatch.setattr(config, "DB_BACKEND", "postgresql")
    db.reset_db(seed_base=True, seed_demo=False)
    from app import wecom

    wecom.clear_token_cache()
    yield


@pytest.fixture
def demo_db(fresh_db):
    """写入完整演示数据（34 个事项），用于页面冒烟与统计口径核对。"""
    db.reset_db(seed_base=True, seed_demo=True)
    yield


@pytest.fixture
def conn():
    c = db.get_conn()
    try:
        yield c
    finally:
        c.close()


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app, base_url="http://testserver") as c:
        yield c


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------

def login(client, userid: str, next_url: str = "/"):
    """模拟登录：POST /login 取得签名会话 Cookie。"""
    r = client.post("/login", data={"userid": userid, "next": next_url}, follow_redirects=False)
    assert r.status_code == 302, f"login failed for {userid}: {r.status_code} {r.text[:200]}"
    return r


def logout(client):
    client.get("/logout", follow_redirects=False)
    client.cookies.clear()


def dt(y: int, m: int, d: int, hh: int = 9, mm: int = 0) -> datetime:
    """构造北京时间 datetime（测试中显式传入，保证日期口径可复现）。"""
    return datetime(y, m, d, hh, mm, tzinfo=TZ)


def err(exc_info) -> tuple[int, str]:
    """从 pytest.raises 结果中取 (status_code, code)。"""
    e = exc_info.value
    return e.status_code, e.code
