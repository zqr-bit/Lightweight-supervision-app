"""组织架构推导权限：战略经营部成员可建单派发、部门负责人审核、高管部门只读全公司。"""

from __future__ import annotations

from datetime import datetime

import pytest

from conftest import login, logout
from app import workflow


def _item(**over):
    data = {
        "title": "战略经营部成员派发的事项", "description": "", "source": "周例会",
        "occurred_on": "2026-11-10", "due_on": "2026-11-20",
        "type_id": 1, "owner_dept_id": 11, "helper_dept_ids": [],
    }
    data.update(over)
    return data


def _to_final_review(conn, creator: str = "zhangwei") -> int:
    now = datetime(2026, 11, 11, 10, 0)
    t = workflow.create_task(conn, creator, _item(), notify=False)
    tid = t["id"]

    def step(actor, action, **kw):
        row = workflow.get_task_row_or_404(conn, tid)
        return workflow.apply_action(conn, tid, actor, action=action, version=row["version"],
                                     now=now, notify=False, **kw)

    step("liqiang", "assign", assignee_id="wangfang")
    step("wangfang", "report", note="推进中")
    step("liqiang", "confirm_progress", note="继续")
    fid = workflow.create_file(conn, "wangfang", "验收单.txt", b"ok", "proof", task_id=tid)["file_id"]
    step("wangfang", "submit_close", note="完成", file_ids=[fid])
    step("liqiang", "approve_dept", note="同意")
    assert workflow.get_task_row_or_404(conn, tid)["stage"] == "final_review"
    return tid


def test_strategy_dept_member_can_create_and_dispatch(conn, client):
    """战略经营部（部门 10）除负责人外的成员：自动获得建单派发权限，无需配置角色。"""
    ctx = workflow.user_context(conn, "liuyang")
    assert ctx["is_creator"] and ctx["can_create"] and not ctx["is_admin"]
    assert "creator" in ctx["roles"]

    login(client, "liuyang")
    home = client.get("/")
    assert home.status_code == 200
    assert 'href="/tasks/new"' in home.text and "新建督办" in home.text
    assert 'href="/admin/config"' not in home.text
    new_page = client.get("/tasks/new")
    assert new_page.status_code == 200
    # 建单人可直接从回执打开派发结果，无需台账权限。
    assert 'id="receiptPanel"' in new_page.text and "DB.go('/tasks/'" in new_page.text
    assert client.get("/admin/config").status_code == 403

    content = "一、电力营销部负责 12 月绿电交易电量预测及申报，请于 2026-11-20 前完成。\n".encode("utf-8")
    r = client.post("/api/v1/files", data={"purpose": "minutes"},
                    files={"file": ("周例会.txt", content, "text/plain")})
    assert r.status_code == 201, r.text
    file_id = r.json()["file_id"]
    r = client.post("/api/v1/minutes/extract", json={"file_id": file_id})
    assert r.status_code == 200 and "candidates" in r.json()

    r = client.post("/api/v1/tasks/batch", json={"items": [
        _item(), _item(title="第二条", owner_dept_id=12),
    ]})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["count"] == 2
    # 派发仍自动落到各主办部门负责人：李强（工程管理部）、赵敏（电力营销部）
    assert [it["reviewer_id"] for it in body["items"]] == ["liqiang", "zhaomin"]
    task_ids = [it["id"] for it in body["items"]]
    for row in body["items"]:
        page = client.get(f"/tasks/{row['id']}")
        assert page.status_code == 200 and row["code"] in page.text and row["reviewer_name"] in page.text
    rows = conn.execute(
        f"SELECT created_by FROM tasks WHERE id IN ({','.join('?' * len(task_ids))})", task_ids
    ).fetchall()
    assert all(r["created_by"] == "liuyang" for r in rows)
    # 战略经营部普通成员不参与指定经办人
    detail = client.get(f"/api/v1/tasks/{task_ids[0]}").json()
    assert "assign" not in detail["allowed_actions"]
    # 自己派发的事项在首页“我经手的”里可见
    related = client.get("/", params={"tab": "related"})
    assert related.status_code == 200
    assert "战略经营部成员派发的事项" in related.text and "第二条" in related.text
    logout(client)


def test_strategy_dept_leader_excluded_from_creator(conn, client):
    """战略经营部的部门负责人不自动获得建单权限（按用户口径“除部门负责人以外”）。"""
    conn.execute("UPDATE memberships SET is_leader = 1 WHERE userid = 'liuyang' AND dept_id = 10")
    ctx = workflow.user_context(conn, "liuyang")
    assert not ctx["is_creator"] and not ctx["can_create"]
    login(client, "liuyang")
    assert client.get("/tasks/new").status_code == 403
    r = client.post("/api/v1/tasks/batch", json={"items": [_item()]})
    assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN"
    logout(client)


def test_strategy_dept_member_cannot_review_or_configure(conn, client):
    """战略经营部普通成员只给建单派发：不能复核销号、不能配置与授权。"""
    tid = _to_final_review(conn, creator="liuyang")
    ctx = workflow.user_context(conn, "liuyang")
    detail = workflow.get_task_detail(conn, ctx, tid)
    assert "approve_final" not in detail["allowed_actions"]
    assert "reject" not in detail["allowed_actions"]
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "liuyang", action="approve_final", version=6,
                              now=datetime(2026, 11, 12, 10, 0), notify=False)
    assert (ei.value.status_code, ei.value.code) == (403, "FORBIDDEN")

    login(client, "liuyang")
    assert client.get("/admin/config").status_code == 403
    assert client.post(f"/api/v1/tasks/{tid}/actions", json={
        "action": "approve_final", "version": 6,
    }).status_code == 403
    assert client.put("/api/v1/org-settings", json={
        "strategy_dept_id": 10, "exec_dept_id": 1,
    }).status_code == 403
    assert client.put("/api/v1/roles/wangfang", json={"roles": []}).status_code == 403
    assert client.post("/api/v1/task-types", json={"name": "临时", "reminder_json": {}}).status_code == 403
    assert client.post("/api/v1/jobs/reminders").status_code == 403
    logout(client)
    # 原管理员仍可复核销号
    res = workflow.apply_action(conn, tid, "zhangwei", action="approve_final", version=6,
                                now=datetime(2026, 11, 12, 10, 0), notify=False)
    assert res["stage"] == "closed"


def test_exec_derived_from_exec_dept_setting(conn, client):
    """高管按“指定部门”自动只读全公司：演示数据中根部门（冯军、宋涛）为高管部门。"""
    for uid in ("fengjun", "songtao"):
        ctx = workflow.user_context(conn, uid)
        assert ctx["is_exec"] and ctx["is_exec_all"] and "exec" in ctx["roles"]
    assert not workflow.user_context(conn, "liuyang")["is_exec"]

    login(client, "zhangwei")
    r = client.put("/api/v1/org-settings", json={"strategy_dept_id": 10, "exec_dept_id": 13})
    assert r.status_code == 200, r.text
    assert r.json()["exec_dept_id"] == 13 and r.json()["exec_dept_name"] == "财务资产部"
    # 改高管部门后：原高管失去只读权限，新部门成员自动只读全公司
    assert not workflow.user_context(conn, "fengjun")["is_exec"]
    zheng = workflow.user_context(conn, "zhengshuang")
    assert zheng["is_exec"] and zheng["is_exec_all"]
    assert client.put("/api/v1/org-settings", json={"strategy_dept_id": 10, "exec_dept_id": 1}).status_code == 200
    assert workflow.user_context(conn, "fengjun")["is_exec_all"]
    logout(client)


def test_org_settings_validation_and_name_fallback(conn, client):
    """组织口径校验：战略经营部必填且不能是根部门；高管部门可留空；缺省按名称识别战略经营部。"""
    assert workflow.org_settings(conn)["strategy_dept_id"] == 10
    # 清空设置后按部门名称“战略经营部”自动识别，高管部门视为未指定
    conn.execute("DELETE FROM app_settings")
    org = workflow.org_settings(conn)
    assert org["strategy_dept_id"] == 10 and org["strategy_dept_name"] == "战略经营部"
    assert org["exec_dept_id"] is None and not workflow.user_context(conn, "fengjun")["is_exec"]

    with pytest.raises(workflow.AppError) as ei:
        workflow.update_org_settings(conn, "liqiang", {"strategy_dept_id": 10})
    assert (ei.value.status_code, ei.value.code) == (403, "FORBIDDEN")
    with pytest.raises(workflow.AppError) as ei:
        workflow.update_org_settings(conn, "zhangwei", {"strategy_dept_id": 1})
    assert (ei.value.status_code, ei.value.code) == (422, "VALIDATION_ERROR")
    with pytest.raises(workflow.AppError) as ei:
        workflow.update_org_settings(conn, "zhangwei", {"strategy_dept_id": 999})
    assert (ei.value.status_code, ei.value.code) == (422, "VALIDATION_ERROR")
    with pytest.raises(workflow.AppError) as ei:
        workflow.update_org_settings(conn, "zhangwei", {"strategy_dept_id": 10, "exec_dept_id": 999})
    assert (ei.value.status_code, ei.value.code) == (422, "VALIDATION_ERROR")

    # 高管部门留空表示不指定
    res = workflow.update_org_settings(conn, "zhangwei", {"strategy_dept_id": 10, "exec_dept_id": ""})
    assert res["exec_dept_id"] is None
    assert not workflow.user_context(conn, "fengjun")["is_exec"]

    login(client, "zhangwei")
    r = client.put("/api/v1/org-settings", json={"strategy_dept_id": 10, "exec_dept_id": None})
    assert r.status_code == 200 and r.json()["exec_dept_id"] is None
    r = client.put("/api/v1/org-settings", json={"strategy_dept_id": "abc"})
    assert r.status_code == 422
    logout(client)


def test_org_config_page_shows_settings_without_role_checkboxes(conn, client):
    login(client, "zhangwei")
    r = client.get("/admin/config", params={"tab": "roles"})
    assert r.status_code == 200
    html = r.text
    assert "组织与权限" in html and 'id="orgSettingsForm"' in html
    assert 'value="10" selected' in html and 'value="1" selected' in html
    assert "战略经营部" in html and "高管部门（只读全公司）" in html
    assert "督办管理员" in html and "张伟" in html
    assert 'name="role_admin"' not in html and 'name="role_exec"' not in html
    assert "编辑角色" not in html and "成员与角色权限" not in html
    logout(client)
