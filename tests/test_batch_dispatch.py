"""一次会议纪要总体派发：批量建单接口、全量校验与页面入口。"""

from __future__ import annotations

import io

from conftest import login, logout


def _upload_minutes(client, content: str = "会议纪要内容", name: str = "2026年第9期月度经营分析会纪要.txt"):
    r = client.post(
        "/api/v1/files",
        files={"file": (name, io.BytesIO(content.encode("utf-8")), "text/plain")},
        data={"purpose": "minutes"},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _item(**kw):
    base = {
        "title": "事项标题", "description": "描述", "type_id": 1, "source": "2026年第9期纪要",
        "occurred_on": "2026-12-20", "due_on": "2026-12-31",
        "owner_dept_id": 11, "helper_dept_ids": [],
    }
    base.update(kw)
    return base


def test_batch_dispatch_creates_all_tasks_in_one_minutes(client, conn):
    login(client, "zhangwei")
    f = _upload_minutes(client)
    items = [
        _item(title="完成 12 月结算单核对", owner_dept_id=11, helper_dept_ids=[12], source_file_id=f["file_id"]),
        _item(title="推进光伏组件验收", owner_dept_id=12, type_id=2, due_on="2026-12-28", source_file_id=f["file_id"]),
        _item(title="编制年度投资计划", owner_dept_id=17, helper_dept_ids=[13, 11], source_file_id=f["file_id"]),
    ]
    r = client.post("/api/v1/tasks/batch", json={"items": items})
    assert r.status_code == 201, r.text
    data = r.json()
    assert data["count"] == 3 and len(data["items"]) == 3
    codes = [it["code"] for it in data["items"]]
    assert codes == sorted(codes) and len(set(codes)) == 3
    assert all(it["stage"] == "pending_assign" for it in data["items"])
    # 审核人解析：三个主办部门均落到各自部门负责人（工程管理部李强 / 电力营销部赵敏 / 投资发展部陈明）
    assert [it["reviewer_id"] for it in data["items"]] == ["liqiang", "zhaomin", "chenming"]

    rows = conn.execute("SELECT * FROM tasks ORDER BY id").fetchall()
    assert len(rows) == 3
    assert [row["title"] for row in rows] == [it["title"] for it in items]
    assert all(row["source_file_id"] == f["file_id"] for row in rows)
    assert all(row["stage"] == "pending_assign" and row["created_by"] == "zhangwei" for row in rows)

    h_first = [r["dept_id"] for r in conn.execute(
        "SELECT dept_id FROM task_helpers WHERE task_id = ?", (data["items"][0]["id"],)).fetchall()]
    assert h_first == [12]
    h_third = sorted(r["dept_id"] for r in conn.execute(
        "SELECT dept_id FROM task_helpers WHERE task_id = ?", (data["items"][2]["id"],)).fetchall())
    assert h_third == [11, 13]

    for it in data["items"]:
        acts = [r["action"] for r in conn.execute(
            "SELECT action FROM events WHERE task_id = ? ORDER BY id", (it["id"],)).fetchall()]
        assert acts == ["create"]
        ns = conn.execute(
            "SELECT kind, status, recipient_id FROM notifications WHERE task_id = ?", (it["id"],)).fetchall()
        assign = [n for n in ns if n["kind"] == "assign_todo"]
        assert len(assign) == 1 and assign[0]["recipient_id"] == it["reviewer_id"]
        assert all(n["status"] == "sent" for n in ns)
    helper_ns = conn.execute(
        "SELECT kind, recipient_id FROM notifications WHERE task_id = ? AND kind = 'helper_notice'",
        (data["items"][0]["id"],)).fetchall()
    assert [n["recipient_id"] for n in helper_ns] == ["zhaomin"]

    listed = client.get("/api/v1/tasks", params={"stage": "pending_assign"}).json()
    assert listed["total"] == 3
    logout(client)


def test_batch_dispatch_is_atomic_when_any_item_invalid(client, conn):
    login(client, "zhangwei")
    items = [
        _item(title="合法一", owner_dept_id=11),
        _item(title="主办部门不存在", owner_dept_id=9999),
        _item(title="合法三", owner_dept_id=12),
    ]
    r = client.post("/api/v1/tasks/batch", json={"items": items})
    assert r.status_code == 422, r.text
    body = r.json()
    assert body["code"] == "VALIDATION_ERROR"
    assert "第 2 条" in body["message"]
    assert conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) AS c FROM events").fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) AS c FROM notifications").fetchone()["c"] == 0
    logout(client)


def test_batch_validation_variants(client, conn):
    login(client, "zhangwei")
    cases = [
        ({}, "请至少保留一条"),
        ({"items": []}, "请至少保留一条"),
        ({"items": "not-a-list"}, "请至少保留一条"),
        ({"items": [None]}, "第 1 条：数据格式不正确"),
        ({"items": [_item(title="")]}, "第 1 条："),
        ({"items": [_item(helper_dept_ids=[11])]}, "第 1 条：协办部门不能与主办部门相同"),
        ({"items": [_item(occurred_on="2026-12-31", due_on="2026-12-01")]}, "第 1 条：截止日期不能早于事项产生时间"),
        ({"items": [dict(_item(), type_id=999)]}, "第 1 条：事项类型不存在或已停用"),
        ({"items": [_item(source_file_id=99999)]}, "第 1 条：来源纪要文件无效"),
        ({"items": [_item() for _ in range(51)]}, "单次最多批量派发 50 条事项"),
    ]
    for payload, frag in cases:
        r = client.post("/api/v1/tasks/batch", json=payload)
        assert r.status_code == 422, (payload, r.status_code, r.text)
        assert frag in r.json()["message"], (payload, r.text)
    assert conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"] == 0
    logout(client)


def test_batch_dispatch_requires_admin(client):
    r = client.post("/api/v1/tasks/batch", json={"items": [_item()]})
    assert r.status_code == 401

    login(client, "liqiang")
    r = client.post("/api/v1/tasks/batch", json={"items": [_item()]})
    assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN"
    logout(client)

    login(client, "fengjun")
    r = client.post("/api/v1/tasks/batch", json={"items": [_item()]})
    assert r.status_code == 403
    logout(client)


def test_new_task_page_supports_batch_review_and_dispatch(client):
    login(client, "zhangwei")
    r = client.get("/tasks/new")
    assert r.status_code == 200
    html = r.text
    assert 'id="itemList"' in html and 'id="dispatchBtn"' in html and 'id="addItemBtn"' in html
    assert "/api/v1/tasks/batch" in html
    assert "核对事项清单" in html and "批量派发" in html
    assert "采用此条" not in html
    logout(client)


def test_copy_multiple_helper_leaders_without_todo(client, conn):
    # 赵敏同时负责两个协办部门，电力营销部另有第二名负责人。
    conn.execute("UPDATE memberships SET is_leader=1 WHERE userid='sunhao' AND dept_id=12")
    conn.execute("INSERT INTO memberships(userid,dept_id,is_leader) VALUES ('zhaomin',13,1)")
    login(client, "liuyang")
    page = client.get("/tasks/new")
    assert "未配置负责人，无法知会" in page.text
    assert page.context["helper_names"]["10"] == []
    result = client.post("/api/v1/tasks", json=_item(helper_dept_ids=[12, 13]))
    assert result.status_code == 201
    tid = result.json()["id"]
    rows = conn.execute(
        "SELECT * FROM notifications WHERE task_id=? AND kind='helper_notice'", (tid,)
    ).fetchall()
    assert sorted(row["recipient_id"] for row in rows) == ["sunhao", "wuqiang", "zhaomin"]
    for row in rows:
        logout(client)
        login(client, row["recipient_id"])
        assert row["status"] == "sent" and "无需办理或回复" in row["content"]
        assert "无需办理或回复" in client.get(row["link"]).text
        assert not client.get("/").context["items"]
        assert client.get("/?tab=related").context["items"][0]["id"] == tid
        assert not client.get(f"/api/v1/tasks/{tid}").json()["allowed_actions"]
        assert client.post(f"/api/v1/tasks/{tid}/actions", json={
            "action": "assign", "version": 1, "assignee_id": "wangfang"
        }).status_code == 403
