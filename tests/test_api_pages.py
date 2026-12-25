"""基于演示数据的页面与接口冒烟：各角色页面状态码、关键内容、建单到销号接口全流程、配置接口。"""

from __future__ import annotations

from conftest import logout, login


def _first(conn, where: str, params: tuple = ()):
    row = conn.execute(f"SELECT id FROM tasks WHERE {where} ORDER BY id LIMIT 1", params).fetchone()
    return row["id"] if row else None


def test_demo_seed_present(conn, demo_db):
    counts = {r["stage"]: r["c"] for r in conn.execute("SELECT stage, COUNT(*) AS c FROM tasks GROUP BY stage")}
    assert counts.get("closed", 0) >= 1
    assert counts.get("working", 0) >= 1
    assert counts.get("progress_review", 0) >= 1
    assert counts.get("dept_review", 0) >= 1
    assert counts.get("final_review", 0) >= 1
    assert counts.get("pending_assign", 0) >= 1
    # 演示转交清单：已停用经办人名下仍有未销号事项
    inactive = conn.execute(
        """SELECT COUNT(*) AS c FROM tasks t JOIN users u ON u.userid = t.assignee_id
           WHERE u.active = 0 AND t.stage != 'closed'"""
    ).fetchone()["c"]
    assert inactive >= 1


def test_role_page_matrix(client, conn, demo_db):
    working_wf = _first(conn, "assignee_id = 'wangfang' AND stage = 'working'")
    dept_rev = _first(conn, "reviewer_id = 'liqiang' AND stage = 'dept_review'")
    prog_rev = _first(conn, "reviewer_id = 'liqiang' AND stage = 'progress_review'")
    pending_li = _first(conn, "reviewer_id = 'liqiang' AND stage = 'pending_assign'")
    final_rev = _first(conn, "stage = 'final_review'")
    closed_t = _first(conn, "stage = 'closed'")
    other_dept = _first(conn, "owner_dept_id = 12")  # 电力营销部主办，与工程管理部王芳无关
    assert all([working_wf, dept_rev, prog_rev, pending_li, final_rev, closed_t, other_dept])

    leftovers = ["档案库", "项目选择", "加签", "演示步骤"]

    # ---- 管理员（张伟）----
    logout(client)
    login(client, "zhangwei")
    r = client.get("/")
    assert r.status_code == 200
    for text in ["经营督办", "我的待办", "待我处理", "我经手的", "已办结", "近期截止", "退回提醒"]:
        assert text in r.text, text
    for bad in leftovers:
        assert bad not in r.text
    assert client.get("/ledger").status_code == 200
    assert client.get("/ledger", params={"bucket": "due", "as_of": "2026-12-31"}).status_code == 200
    # 未知口径参数被忽略，按全部事项展示
    assert client.get("/ledger", params={"bucket": "unknown"}).status_code == 200
    assert client.get("/tasks/new").status_code == 200
    r = client.get("/stats")
    assert r.status_code == 200 and "闭环率" in r.text and "如期闭环率" in r.text and "统计口径" in r.text
    assert client.get("/stats", params={"as_of": "2026-11-30"}).status_code == 200
    for tab in ("types", "roles", "notifications"):
        r = client.get("/admin/config", params={"tab": tab})
        assert r.status_code == 200, tab
    assert client.get(f"/tasks/{closed_t}").status_code == 200
    r = client.get("/tasks/99999")
    assert r.status_code == 404 and "事项不存在" in r.text
    r = client.get(f"/tasks/{final_rev}/review")
    assert r.status_code == 200 and "复核" in r.text

    # ---- 部门负责人（李强）----
    logout(client)
    login(client, "liqiang")
    r = client.get("/")
    assert r.status_code == 200 and "我的待办" in r.text
    assert client.get("/ledger").status_code == 200
    assert client.get("/stats").status_code == 200
    assert client.get("/tasks/new").status_code == 403
    assert client.get("/admin/config").status_code == 403
    r = client.get(f"/tasks/{dept_rev}/review")
    assert r.status_code == 200
    for text in ["负责人审核", "历次办理记录", "审核动作", "审核通过", "退回"]:
        assert text in r.text, text
    r = client.get(f"/tasks/{prog_rev}/review")
    assert r.status_code == 200 and "确认进度" in r.text
    r = client.get(f"/tasks/{pending_li}")
    assert r.status_code == 200 and "指定经办人" in r.text

    # ---- 经办人（王芳）----
    logout(client)
    login(client, "wangfang")
    r = client.get("/")
    assert r.status_code == 200 and "我的待办" in r.text
    for path in ("/ledger", "/stats", "/tasks/new", "/admin/config"):
        assert client.get(path).status_code == 403, path
    r = client.get(f"/tasks/{working_wf}")
    assert r.status_code == 200 and "办理记录" in r.text
    r = client.get(f"/tasks/{working_wf}/fill")
    assert r.status_code == 200 and "日常填报进度" in r.text and "进度说明" in r.text
    r = client.get(f"/tasks/{working_wf}/fill", params={"mode": "close"})
    assert r.status_code == 200 and "证明附件" in r.text and "完成说明" in r.text
    # 非审核阶段访问审核页 → 跳回详情并提示；处于审核阶段但不是当前审核人 → 403
    r = client.get(f"/tasks/{working_wf}/review", follow_redirects=False)
    assert r.status_code == 302 and f"/tasks/{working_wf}" in r.headers["location"]
    r = client.get(f"/tasks/{dept_rev}/review")
    assert r.status_code == 403 and "仅主办部门负责人可审核" in r.text
    r = client.get(f"/tasks/{other_dept}")
    assert r.status_code == 403
    r = client.get("/tasks/abc")
    assert r.status_code == 422
    assert client.get(f"/tasks/{working_wf}/fill", params={"mode": "progress"}).status_code == 200

    # ---- 高管（冯军）：只读全公司 ----
    logout(client)
    login(client, "fengjun")
    assert client.get("/").status_code == 200
    assert client.get("/ledger").status_code == 200
    r = client.get("/stats")
    assert r.status_code == 200 and "部门明细" in r.text
    for path in ("/tasks/new", "/admin/config"):
        assert client.get(path).status_code == 403, path
    assert client.get(f"/tasks/{dept_rev}").status_code == 200
    # 高管只读：详情可看，但审核页仅当前环节审核人可进入
    r = client.get(f"/tasks/{dept_rev}/review")
    assert r.status_code == 403 and "仅主办部门负责人可审核" in r.text
    assert client.get(f"/tasks/{final_rev}/review").status_code == 403


def test_static_assets_and_mobile_styles(client):
    r = client.get("/static/css/app.css")
    assert r.status_code == 200
    css = r.text
    assert "#F6F8F8" in css and "#123453" in css and "#006F9E" in css and "#D3E1E6" in css
    assert "@media (max-width: 820px)" in css
    assert "data-label" in css and ".data-table.responsive" in css
    r = client.get("/static/js/app.js")
    assert r.status_code == 200 and "window.DB" in r.text
    assert client.get("/static/img/banner.svg").status_code == 200
    r = client.get("/static/img/logo.png")
    assert r.status_code == 200 and r.content[:4] == b"\x89PNG"


def test_api_full_flow_create_to_close(client, conn, demo_db):
    login(client, "zhangwei")
    payload = {
        "title": "接口联调：完成年度合同台账归档",
        "description": "整理 2026 年度合同台账并归档。",
        "source": "验收测试",
        "occurred_on": "2026-12-25",
        "due_on": "2027-01-10",
        "type_id": 3,
        "owner_dept_id": 11,
        "helper_dept_ids": [12],
    }
    r = client.post("/api/v1/tasks", json=payload)
    assert r.status_code == 201, r.text
    created = r.json()
    tid = created["id"]
    assert created["stage"] == "pending_assign" and created["reviewer_id"] == "liqiang"
    assert created["reviewer_name"] == "李强" and created["version"] == 1

    # 新事项在首页/台账/详情中可见
    assert client.get(f"/api/v1/tasks/{tid}").status_code == 200
    assert client.get(f"/tasks/{tid}").status_code == 200

    # 负责人指派（李强）
    logout(client)
    login(client, "liqiang")
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={"action": "assign", "version": 1, "assignee_id": "wangfang"})
    assert r.status_code == 200 and r.json()["stage"] == "working" and r.json()["version"] == 2

    # 重复提交旧版本号 → 409 VERSION_CONFLICT
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={"action": "assign", "version": 1, "assignee_id": "wangfang"})
    assert r.status_code == 409 and r.json()["code"] in ("VERSION_CONFLICT", "STAGE_CONFLICT")

    # 经办人填报进度（王芳）
    logout(client)
    login(client, "wangfang")
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={"action": "report", "version": 2, "note": "已梳理合同清单。"})
    assert r.status_code == 200 and r.json()["stage"] == "progress_review" and r.json()["version"] == 3
    # 待确认进度阶段经办人再次填报 → 409（阶段不符）
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={"action": "report", "version": 3, "note": "x"})
    assert r.status_code == 409 and r.json()["code"] == "STAGE_CONFLICT"

    # 负责人确认进度
    logout(client)
    login(client, "liqiang")
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={"action": "confirm_progress", "version": 3, "note": "继续推进"})
    assert r.status_code == 200 and r.json()["stage"] == "working" and r.json()["version"] == 4

    # 经办人上传证明附件并申请闭环
    logout(client)
    login(client, "wangfang")
    r = client.post(f"/api/v1/tasks/{tid}/actions",
                    json={"action": "submit_close", "version": 4, "note": "台账已归档", "file_ids": []})
    assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"
    r = client.post("/api/v1/files", data={"purpose": "proof", "task_id": str(tid)},
                    files={"file": ("合同台账归档清单.txt", "归档清单内容".encode("utf-8"), "text/plain")})
    assert r.status_code == 201
    fid = r.json()["file_id"]
    r = client.post(f"/api/v1/tasks/{tid}/actions",
                    json={"action": "submit_close", "version": 4, "note": "台账已归档", "file_ids": [fid]})
    assert r.status_code == 200 and r.json()["stage"] == "dept_review" and r.json()["version"] == 5

    # 负责人审核：旧版本号 → 409 VERSION_CONFLICT
    logout(client)
    login(client, "liqiang")
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={"action": "approve_dept", "version": 4, "note": "同意"})
    assert r.status_code == 409 and r.json()["code"] == "VERSION_CONFLICT"
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={"action": "approve_dept", "version": 5, "note": "同意"})
    assert r.status_code == 200 and r.json()["stage"] == "final_review" and r.json()["version"] == 6

    # 战略经营部复核销号
    logout(client)
    login(client, "zhangwei")
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={"action": "approve_final", "version": 6, "note": "准予销号"})
    assert r.status_code == 200 and r.json()["stage"] == "closed" and r.json()["version"] == 7
    assert r.json()["closed_at"]

    detail = client.get(f"/api/v1/tasks/{tid}").json()
    assert detail["stage"] == "closed" and detail["allowed_actions"] == []
    assert detail["display_status"] == "on_time_closed"
    assert [e["action"] for e in detail["events"]] == [
        "create", "assign", "report", "confirm_progress", "submit_close", "approve_dept", "approve_final"]
    close_ev = [e for e in detail["events"] if e["action"] == "submit_close"][0]
    assert close_ev["files"][0]["file_id"] == fid and close_ev["files"][0]["name"] == "合同台账归档清单.txt"

    # 流程消息已写入通知表（开发环境模拟发送成功）
    rows = conn.execute("SELECT kind, status, last_error FROM notifications WHERE task_id = ?", (tid,)).fetchall()
    kinds = {r["kind"] for r in rows}
    assert len(kinds) >= 4, kinds
    assert all(r["status"] == "sent" and r["last_error"] == "mock" for r in rows)
    r = client.get("/api/v1/notifications", params={"limit": 100})
    assert r.status_code == 200 and len(r.json()["items"]) > 0

    # 非审核人越权动作 → 403
    logout(client)
    login(client, "wangfang")
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={"action": "reject", "version": 7, "note": "x"})
    assert r.status_code in (403, 409)


def test_api_validation_and_unknown_task(client, demo_db):
    login(client, "zhangwei")
    r = client.post("/api/v1/tasks", json={"title": ""})
    assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"
    r = client.post("/api/v1/tasks/99999/actions", json={"action": "approve_final", "version": 1})
    assert r.status_code == 404 and r.json()["code"] == "TASK_NOT_FOUND"
    r = client.post("/api/v1/tasks/1/actions", json={"version": 1})
    assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"
    r = client.get("/api/v1/tasks/99999")
    assert r.status_code == 404 and r.json()["code"] == "TASK_NOT_FOUND"
    r = client.get("/api/v1/tasks", params={"bucket": "nope"})
    assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"


def test_admin_config_and_org_apis(client, conn, demo_db):
    login(client, "zhangwei")
    r = client.get("/api/v1/me")
    assert r.status_code == 200
    me = r.json()
    assert me["userid"] == "zhangwei" and me["is_admin"] is True and me["dept_name"] == "战略经营部"
    assert me["display"] == "战略经营部 / 督办管理员"

    r = client.get("/api/v1/task-types")
    assert r.status_code == 200 and len(r.json()["items"]) >= 4
    r = client.post("/api/v1/task-types", json={
        "name": "接口新增类型", "active": True,
        "reminder_json": {"period": "interval", "every_days": 10, "time": "09:00", "lead_days": 2,
                          "overdue_every_days": 2},
    })
    assert r.status_code == 201
    type_id = r.json()["id"]
    r = client.put(f"/api/v1/task-types/{type_id}", json={"reminder_json": {"period": "weekly", "weekday": 3,
                                                                              "time": "08:30", "lead_days": 1,
                                                                              "overdue_every_days": 1}})
    assert r.status_code == 200 and r.json()["reminder_json"]["weekday"] == 3
    r = client.put(f"/api/v1/task-types/{type_id}", json={"reminder_json": {"period": "weekly"}})
    assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"
    r = client.post("/api/v1/task-types", json={"name": "接口新增类型", "reminder_json": {
        "period": "weekly", "weekday": 1, "time": "09:00"}})
    assert r.status_code == 422  # 重名

    # 授权：让王芳成为电力营销部指定审核人 → 统计可见范围变为本人负责部门
    r = client.put("/api/v1/roles/wangfang", json={"roles": [{"role": "reviewer", "scope_dept_id": 12}]})
    assert r.status_code == 200
    assert {"role": "reviewer", "scope_dept_id": 12} in r.json()["roles"]
    r = client.put("/api/v1/roles/wangfang", json={"roles": [{"role": "reviewer"}]})
    assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"
    r = client.put("/api/v1/roles/nobody", json={"roles": []})
    assert r.status_code == 404

    # 组织查询
    r = client.get("/api/v1/org", params={"dept_id": 11})
    assert r.status_code == 200
    users = {u["userid"] for u in r.json()["users"]}
    assert {"liqiang", "wangfang", "chenjie"}.issubset(users)
    r = client.get("/api/v1/org", params={"q": "王芳"})
    assert r.status_code == 200 and any(u["name"] == "王芳" for u in r.json()["users"])

    # 管理员触发提醒任务（开发环境写模拟消息日志）
    r = client.post("/api/v1/jobs/reminders")
    assert r.status_code == 200
    body = r.json()
    assert {"now", "planned", "scanned", "sent", "failed", "cancelled", "skipped", "provider"} <= set(body)
    assert body["provider"] == "mock"

    # 通知接口：非管理员 403
    logout(client)
    login(client, "liqiang")
    assert client.get("/api/v1/notifications").status_code == 403
    assert client.post("/api/v1/task-types", json={"name": "x"}).status_code == 403
    assert client.put("/api/v1/roles/wangfang", json={"roles": []}).status_code == 403
