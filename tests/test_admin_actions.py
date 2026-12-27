"""管理员改派审核人、更正、作废、权限边界（不可代派），以及高管分管范围。"""

from __future__ import annotations

import pytest

from conftest import dt, err, login
from app import workflow


def _pending(conn, **over):
    data = {
        "title": "待指派事项", "description": "", "source": "周例会",
        "occurred_on": "2026-11-10", "due_on": "2026-11-20",
        "type_id": 1, "owner_dept_id": 11, "helper_dept_ids": [],
    }
    data.update(over)
    return workflow.create_task(conn, "zhangwei", data, now=dt(2026, 11, 10), notify=False)


def test_only_reviewer_can_assign(conn):
    """战略经营部管理员不指定经办人：待指定阶段只能由主办部门负责人（审核人）指派。"""
    t = _pending(conn)
    admin = workflow.user_context(conn, "zhangwei")
    detail = workflow.get_task_detail(conn, admin, t["id"])
    assert "assign" not in detail["allowed_actions"]
    assert detail["assignees"] == []
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, t["id"], "zhangwei", action="assign", version=1,
                              assignee_id="wangfang", now=dt(2026, 11, 11), notify=False)
    assert err(ei) == (403, "FORBIDDEN")
    assert workflow.get_task_row_or_404(conn, t["id"])["stage"] == "pending_assign"

    r = workflow.apply_action(conn, t["id"], "liqiang", action="assign", version=1,
                              assignee_id="wangfang", now=dt(2026, 11, 11), notify=False)
    assert r["stage"] == "working"
    ev = [e for e in workflow.list_events(conn, t["id"]) if e["action"] == "assign"][0]
    assert ev["note"] == "指派 王芳 为经办人"


def test_reassign_reviewer_when_inactive(conn):
    t = _pending(conn)
    tid = t["id"]
    conn.execute("UPDATE users SET active = 0 WHERE userid = 'liqiang'")
    admin = workflow.user_context(conn, "zhangwei")
    row = workflow.get_task_row_or_404(conn, tid)
    assert "reassign_reviewer" in workflow.allowed_actions(conn, admin, row)

    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "chenjie", action="reassign_reviewer", version=1,
                              reviewer_id="chenjie")
    assert err(ei) == (403, "FORBIDDEN")

    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "zhangwei", action="reassign_reviewer", version=1,
                              reviewer_id="sunhao")
    assert err(ei) == (422, "VALIDATION_ERROR")

    r = workflow.apply_action(conn, tid, "zhangwei", action="reassign_reviewer", version=1,
                              reviewer_id="chenjie", now=dt(2026, 11, 11), notify=False)
    assert r["version"] == 2
    row = workflow.get_task_row_or_404(conn, tid)
    assert row["reviewer_id"] == "chenjie" and row["stage"] == "pending_assign"

    # 指定审核人即使不属于主办部门编制，只要角色范围匹配也可接任
    workflow.set_user_roles(conn, "zhangwei", "chenming", {"roles": [{"role": "reviewer", "scope_dept_id": 11}]})
    r = workflow.apply_action(conn, tid, "zhangwei", action="reassign_reviewer", version=2,
                              reviewer_id="chenming", notify=False)
    assert r["version"] == 3
    workflow.apply_action(conn, tid, "zhangwei", action="reassign_reviewer", version=3,
                          reviewer_id="chenjie", notify=False)

    # 新审核人可以继续指派
    r = workflow.apply_action(conn, tid, "chenjie", action="assign", version=4,
                              assignee_id="wangfang", notify=False)
    assert r["stage"] == "working"

    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "zhangwei", action="reassign_reviewer", version=5,
                              reviewer_id="chenjie")
    assert err(ei) == (422, "VALIDATION_ERROR")


def test_sync_open_reviewers_follows_resolution(conn):
    t = _pending(conn)
    workflow.set_user_roles(conn, "zhangwei", "chenming", {"roles": [{"role": "reviewer", "scope_dept_id": 11}]})
    conn.execute("UPDATE memberships SET is_leader = 0 WHERE userid = 'liqiang' AND dept_id = 11")
    resolved = workflow.resolve_reviewer(conn, 11)
    assert resolved["userid"] == "chenming"
    res = workflow.sync_open_reviewers(conn, "zhangwei", dept_id=11, notify=False)
    assert res["updated_count"] == 1
    assert workflow.get_task_row_or_404(conn, t["id"])["reviewer_id"] == "chenming"
    events = workflow.list_events(conn, t["id"])
    assert events[-1]["action"] == "reassign_reviewer"


def test_amend_and_cancel(conn):
    t = _pending(conn)
    tid = t["id"]
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "liqiang", action="amend", version=1,
                              payload={"title": "越权更正"})
    assert err(ei) == (403, "FORBIDDEN")

    r = workflow.apply_action(
        conn, tid, "zhangwei", action="amend", version=1,
        payload={"title": "更正后的标题", "due_on": "2026-11-25", "note": "调整期限"},
        notify=False,
    )
    assert r["version"] == 2
    row = workflow.get_task_row_or_404(conn, tid)
    assert row["title"] == "更正后的标题" and row["due_on"] == "2026-11-25"
    amend_note = [e["note"] for e in workflow.list_events(conn, tid) if e["action"] == "amend"][-1]
    assert "标题" in amend_note and "截止日期" in amend_note

    r = workflow.apply_action(
        conn, tid, "zhangwei", action="amend", version=2,
        payload={"title": "只改标题", "due_on": "2026-11-25", "owner_dept_id": 11},
        notify=False,
    )
    assert r["version"] == 3
    only_title = [e["note"] for e in workflow.list_events(conn, tid) if e["action"] == "amend"][-1]
    assert only_title.startswith("更正：标题")
    assert "截止日期" not in only_title and "主办部门" not in only_title

    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "zhangwei", action="amend", version=3,
                              payload={"due_on": "2026-11-01"})
    assert err(ei) == (422, "VALIDATION_ERROR")

    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "zhangwei", action="cancel", version=3, note="")
    assert err(ei) == (422, "VALIDATION_ERROR")

    r = workflow.apply_action(conn, tid, "zhangwei", action="cancel", version=3,
                              note="建错部门，作废重报", notify=False)
    assert r["stage"] == "cancelled"
    row = workflow.get_task_row_or_404(conn, tid)
    assert row["closed_at"] is None
    detail = workflow.get_task_detail(conn, workflow.user_context(conn, "zhangwei"), tid)
    assert detail["allowed_actions"] == []
    assert detail["stage_label"] == "已作废"

    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "zhangwei", action="reopen", version=3, note="不应存在")
    assert err(ei) == (422, "VALIDATION_ERROR")


def test_cancel_excluded_from_stats(conn):
    t = _pending(conn, due_on="2026-11-20")
    workflow.apply_action(conn, t["id"], "zhangwei", action="cancel", version=1,
                          note="误建", notify=False, now=dt(2026,11,23))
    assert workflow.compute_stats(conn,as_of="2026-11-22")["totals"]["tasks"] == 1
    stats = workflow.compute_stats(conn, as_of="2026-11-30")
    assert stats["totals"]["tasks"] == 0
    assert stats["totals"]["expired"] == 0


def test_detail_submit_close_fields(conn):
    t = _pending(conn)
    tid = t["id"]
    # The assignment must predate the historical submission and statistics cutoff.
    workflow.apply_action(conn, tid, "liqiang", action="assign", version=1, assignee_id="wangfang",
                          now=dt(2026,11,11), notify=False)
    fid = workflow.create_file(conn, "wangfang", "验收.txt", b"ok", "proof", task_id=tid)["file_id"]
    workflow.apply_action(conn, tid, "wangfang", action="submit_close", version=2, note="完成",
                          file_ids=[fid], now=dt(2026, 11, 18), notify=False)
    detail = workflow.get_task_detail(conn, workflow.user_context(conn, "wangfang"), tid)
    assert detail["last_submit_close_at"].startswith("2026-11-18")
    assert detail["assignee_submitted_on_time"] is True
    stats = workflow.compute_stats(conn, as_of="2026-11-30")
    assert stats["totals"]["submitted_on_time"] == 1
    assert stats["totals"]["close_rate"] == 0.0  # 尚未复核销号，闭环率仍按销号日


def test_exec_scope_dept(conn, client):
    # 冯军属于高管部门（根部门）自动只读全公司；限定部门范围的高管用 role 接口补充（此处用郑爽）
    workflow.set_user_roles(conn, "zhangwei", "zhengshuang", {
        "roles": [{"role": "exec", "scope_dept_id": 11}],
    })
    ctx = workflow.user_context(conn, "zhengshuang")
    assert ctx["is_exec"] and not ctx["is_exec_all"]
    assert ctx["exec_scopes"] == [11]
    assert workflow.stats_scope_depts(conn, ctx) == [11]

    workflow.create_task(conn, "zhangwei", {
        "title": "营销事项", "description": "", "source": "纪要",
        "occurred_on": "2026-11-10", "due_on": "2026-11-20",
        "type_id": 1, "owner_dept_id": 12, "helper_dept_ids": [],
    }, notify=False)
    workflow.create_task(conn, "zhangwei", {
        "title": "工程事项", "description": "", "source": "纪要",
        "occurred_on": "2026-11-10", "due_on": "2026-11-20",
        "type_id": 1, "owner_dept_id": 11, "helper_dept_ids": [],
    }, notify=False)

    login(client, "zhengshuang")
    r = client.get("/api/v1/stats")
    assert r.status_code == 200
    assert r.json()["totals"]["tasks"] == 1
    r = client.get("/api/v1/stats", params={"dept_id": 12})
    assert r.status_code == 403
    r = client.get("/api/v1/tasks", params={"page_size": 50})
    titles = {it["title"] for it in r.json()["items"]}
    assert "工程事项" in titles and "营销事项" not in titles


def test_admin_actions_api_and_pages(client, conn):
    t = _pending(conn)
    login(client, "zhangwei")
    r = client.get(f"/tasks/{t['id']}")
    assert r.status_code == 200
    # 详情页只保留日常办理动作：管理员不能指定经办人，也不出现“改派审核人”这类人员配置入口
    assert "等待其指定经办人" in r.text and "更正事项信息" in r.text and "作废事项" in r.text
    assert 'id="assignBtn"' not in r.text
    assert "改派审核人" not in r.text and 'id="reassignSelect"' not in r.text
    r = client.post(f"/api/v1/tasks/{t['id']}/actions", json={
        "action": "reassign_reviewer", "version": 1, "reviewer_id": "chenjie",
    })
    assert r.status_code == 200 and r.json()["version"] == 2
    r = client.patch(f"/api/v1/tasks/{t['id']}", json={"version": 2, "title": "接口更正标题"})
    assert r.status_code == 200
    detail = client.get(f"/api/v1/tasks/{t['id']}").json()
    assert detail["title"] == "接口更正标题"
    assert "last_submit_close_at" in detail
    r = client.post("/api/v1/jobs/sync-reviewers", json={})
    assert r.status_code == 200 and "updated_count" in r.json()
    r = client.get("/admin/config", params={"tab": "roles"})
    assert r.status_code == 200
    # 组织与权限按通讯录自动推导：不逐人配置角色，只设置战略经营部与高管部门
    assert "组织与权限" in r.text and 'id="orgSettingsForm"' in r.text
    assert 'name="strategy_dept_id"' in r.text and 'name="exec_dept_id"' in r.text
    assert "成员与角色权限" not in r.text and 'name="role_reviewer"' not in r.text
    assert "指定审核人" not in r.text and "部门审核人总览" not in r.text
