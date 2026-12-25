"""附件上传与下载鉴权测试：格式/大小/空文件、纪要仅管理员、证明仅经办人、下载越权、路径穿越。"""

from __future__ import annotations

import pytest

from conftest import dt, login
from app import config, db, workflow


def _working_task(conn, assignee="wangfang") -> int:
    t = workflow.create_task(conn, "zhangwei", {
        "title": "完成结算单核对", "description": "", "source": "月度经营分析会纪要",
        "occurred_on": "2026-11-01", "due_on": "2026-11-20", "type_id": 2,
        "owner_dept_id": 11, "helper_dept_ids": [],
    }, now=dt(2026, 11, 2), notify=False)
    workflow.apply_action(conn, t["id"], "liqiang", action="assign", version=1, assignee_id=assignee,
                          now=dt(2026, 11, 2, 10, 0), notify=False)
    return t["id"]


def _upload(client, filename, content, purpose="proof", task_id=None):
    data = {"purpose": purpose}
    if task_id is not None:
        data["task_id"] = str(task_id)
    return client.post("/api/v1/files", data=data, files={"file": (filename, content, "text/plain")})


def test_upload_requires_login_and_valid_purpose(client, conn):
    tid = _working_task(conn)
    r = _upload(client, "验收单.txt", b"data", purpose="proof", task_id=tid)
    assert r.status_code == 401 and r.json()["code"] == "UNAUTHENTICATED"

    login(client, "wangfang")
    r = _upload(client, "验收单.txt", b"data", purpose="avatar", task_id=tid)
    assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"
    r = _upload(client, "验收单.exe", b"data", purpose="proof", task_id=tid)
    assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"
    r = _upload(client, "验收单.txt", b"", purpose="proof", task_id=tid)
    assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"
    r = _upload(client, "验收单", b"data", purpose="proof", task_id=tid)  # 无扩展名
    assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"


def test_upload_too_large_returns_413(client, conn, monkeypatch):
    tid = _working_task(conn)
    login(client, "wangfang")
    monkeypatch.setattr(config, "MAX_UPLOAD_BYTES", 8)
    r = _upload(client, "验收单.txt", b"0123456789", purpose="proof", task_id=tid)
    assert r.status_code == 413 and r.json()["code"] == "FILE_TOO_LARGE"
    r = _upload(client, "验收单.txt", b"01234567", purpose="proof", task_id=tid)
    assert r.status_code == 201


def test_minutes_upload_only_admin_and_filename_sanitized(client):
    login(client, "liqiang")
    r = _upload(client, "周例会纪要.txt", "会议内容".encode("utf-8"), purpose="minutes")
    assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN"

    login(client, "zhangwei")
    r = _upload(client, "../../evil/周例会纪要.txt", "会议内容".encode("utf-8"), purpose="minutes")
    assert r.status_code == 201
    body = r.json()
    assert body["name"] == "周例会纪要.txt"  # 目录部分被去掉
    assert body["size"] == len("会议内容".encode("utf-8"))
    # 文件保存在私有 uploads 目录，文件名使用随机 storage_key
    import sqlite3
    c = sqlite3.connect(str(config.DB_PATH))
    key = c.execute("SELECT storage_key FROM files WHERE id = ?", (body["file_id"],)).fetchone()[0]
    c.close()
    assert key.endswith(".txt") and "/" not in key and ".." not in key
    assert (config.UPLOAD_DIR / key).is_file()


def test_proof_upload_only_assignee_and_working_stage(client, conn):
    tid = _working_task(conn)

    # 非经办人（审核人 / 其他部门成员 / 管理员）不能上传证明附件
    for userid in ("liqiang", "sunhao", "zhangwei"):
        login(client, userid)
        r = _upload(client, "验收单.txt", b"proof", purpose="proof", task_id=tid)
        assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN", userid

    # 事项不存在
    login(client, "wangfang")
    r = _upload(client, "验收单.txt", b"proof", purpose="proof", task_id=99999)
    assert r.status_code == 404 and r.json()["code"] == "TASK_NOT_FOUND"
    r = _upload(client, "验收单.txt", b"proof", purpose="proof", task_id=None)
    assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"

    # 正常上传
    r = _upload(client, "验收单.txt", b"proof-content", purpose="proof", task_id=tid)
    assert r.status_code == 201
    fid = r.json()["file_id"]

    # 非工作阶段（如待部门审核）不能上传
    workflow.apply_action(conn, tid, "wangfang", action="report", version=2, note="推进中", notify=False)
    workflow.apply_action(conn, tid, "liqiang", action="confirm_progress", version=3, notify=False)
    workflow.apply_action(conn, tid, "wangfang", action="submit_close", version=4, note="完成",
                          file_ids=[fid], notify=False)
    r = _upload(client, "补充.txt", b"more", purpose="proof", task_id=tid)
    assert r.status_code == 409 and r.json()["code"] == "STAGE_CONFLICT"


def test_download_permissions(client, conn):
    tid = _working_task(conn)
    fid = workflow.create_file(conn, "wangfang", "验收单.txt", b"proof-content", "proof", task_id=tid)["file_id"]

    # 未登录 → 401
    r = client.get(f"/api/v1/files/{fid}")
    assert r.status_code == 401 and r.json()["code"] == "UNAUTHENTICATED"

    # 上传人（经办人）可下载，响应带 nosniff
    login(client, "wangfang")
    r = client.get(f"/api/v1/files/{fid}")
    assert r.status_code == 200 and r.content == b"proof-content"
    assert r.headers.get("x-content-type-options") == "nosniff"
    assert "no-store" in r.headers.get("cache-control", "")

    # 审核人（可查看该事项）可下载
    login(client, "liqiang")
    assert client.get(f"/api/v1/files/{fid}").status_code == 200

    # 管理员可下载
    login(client, "zhangwei")
    assert client.get(f"/api/v1/files/{fid}").status_code == 200

    # 与事项无关的成员不可下载（电力营销部孙浩）
    login(client, "sunhao")
    r = client.get(f"/api/v1/files/{fid}")
    assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN"

    # 不存在的文件
    login(client, "zhangwei")
    r = client.get("/api/v1/files/99999")
    assert r.status_code == 404 and r.json()["code"] == "FILE_NOT_FOUND"


def test_source_minutes_visible_only_to_related_users(client, conn):
    # 纪要来源文件：只有能看到引用它的事项的人可以下载
    minutes_file = workflow.create_file(conn, "zhangwei", "周例会纪要.txt", "纪要正文".encode("utf-8"), "minutes")
    t = workflow.create_task(conn, "zhangwei", {
        "title": "落实周例会要求", "description": "", "source": "周例会纪要",
        "occurred_on": "2026-11-01", "due_on": "2026-11-20", "type_id": 1,
        "owner_dept_id": 11, "helper_dept_ids": [], "source_file_id": minutes_file["file_id"],
    }, now=dt(2026, 11, 2), notify=False)

    # 无关成员（安全监察部何平）不可下载纪要
    login(client, "heping")
    r = client.get(f"/api/v1/files/{minutes_file['file_id']}")
    assert r.status_code == 403
    # 事项审核人（李强）可下载
    login(client, "liqiang")
    r = client.get(f"/api/v1/files/{minutes_file['file_id']}")
    assert r.status_code == 200 and r.content == "纪要正文".encode("utf-8")
    # 已停用账号的会话失效
    conn.execute("UPDATE users SET active = 0 WHERE userid = 'liqiang'")
    r = client.get(f"/api/v1/files/{minutes_file['file_id']}")
    assert r.status_code == 401 and r.json()["code"] == "UNAUTHENTICATED"
    assert t["stage"] == "pending_assign"


def test_file_missing_on_disk_returns_404(client, conn):
    tid = _working_task(conn)
    fid = workflow.create_file(conn, "wangfang", "验收单.txt", b"data", "proof", task_id=tid)["file_id"]
    import sqlite3
    c = sqlite3.connect(str(config.DB_PATH))
    key = c.execute("SELECT storage_key FROM files WHERE id = ?", (fid,)).fetchone()[0]
    c.close()
    (config.UPLOAD_DIR / key).unlink()
    login(client, "zhangwei")
    r = client.get(f"/api/v1/files/{fid}")
    assert r.status_code == 404 and r.json()["code"] == "FILE_NOT_FOUND"


def test_stored_file_path_blocks_traversal():
    assert db.stored_file_path("../app.db") is None
    assert db.stored_file_path("..\\app.db") is None
    assert db.stored_file_path("sub/dir.txt") is None
    assert db.stored_file_path("/etc/passwd") is None
    assert db.stored_file_path("") is None
    assert db.stored_file_path("a" * 32 + ".txt") is None  # 不存在
    key = db.save_upload_bytes(b"hello", "测试.txt")
    path = db.stored_file_path(key)
    assert path is not None and path.read_bytes() == b"hello"
    # 不存在的扩展名保存为 .bin，仍可解析
    key2 = db.save_upload_bytes(b"x", "noext")
    assert key2.endswith(".bin") and db.stored_file_path(key2) is not None
