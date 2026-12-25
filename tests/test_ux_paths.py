"""体验路径：建单入口、管理员待派发、退回后填报模式、空态提示与退出登录。"""

from __future__ import annotations

from conftest import login, logout
from app import workflow


def _pending(conn, **over):
    data = {
        "title": "待指派事项", "description": "", "source": "周例会",
        "occurred_on": "2026-11-10", "due_on": "2026-11-20",
        "type_id": 1, "owner_dept_id": 11, "helper_dept_ids": [],
    }
    data.update(over)
    return workflow.create_task(conn, "zhangwei", data, notify=False)


def test_admin_create_entry_on_home_ledger_and_nav(client, demo_db):
    login(client, "zhangwei")
    home = client.get("/")
    assert home.status_code == 200
    assert 'href="/tasks/new"' in home.text
    assert "新建督办" in home.text
    assert "退出" in home.text
    ledger = client.get("/ledger")
    assert ledger.status_code == 200
    assert 'href="/tasks/new"' in ledger.text
    assert "新建督办" in ledger.text
    config = client.get("/admin/config")
    assert config.status_code == 200
    assert 'href="/tasks/new"' in config.text
    assert client.get("/tasks/new").status_code == 200

    logout(client)
    login(client, "liqiang")
    home_lead = client.get("/")
    assert home_lead.status_code == 200
    assert 'href="/tasks/new"' not in home_lead.text
    assert "新建督办" not in home_lead.text
    assert "退出" in home_lead.text
    assert client.get("/tasks/new").status_code == 403

    logout(client)
    login(client, "wangfang")
    home_staff = client.get("/")
    assert 'href="/tasks/new"' not in home_staff.text
    assert "退出" in home_staff.text


def test_pending_assign_goes_to_dept_leader_not_admin(client, conn, demo_db):
    """按开发方案流程：待指定经办人由主办部门负责人（李强）指派，战略经营部只查看不指派。"""
    pending_id = conn.execute(
        "SELECT id FROM tasks WHERE stage = 'pending_assign' ORDER BY id LIMIT 1"
    ).fetchone()["id"]
    login(client, "zhangwei")
    home = client.get("/")
    assert home.status_code == 200
    assert "待指定经办人" in home.text
    assert "查看待派发清单" in home.text
    assert "/ledger?stage=pending_assign" in home.text
    assert "待复核销号" in home.text
    # 管理员待办里没有待指派事项，也不出现“指定经办人”按钮
    assert f"/tasks/{pending_id}#action" not in home.text
    assert ">指定经办人</a>" not in home.text

    data = workflow.home_data(conn, workflow.user_context(conn, "zhangwei"))
    assert not [d for d in data["todo"] if d["stage"] == "pending_assign"]
    assert data["counts"]["pending_assign"] >= 1

    ledger = client.get("/ledger", params={"stage": "pending_assign"})
    assert ledger.status_code == 200
    assert "待指定经办人" in ledger.text
    logout(client)

    login(client, "liqiang")
    home_lead = client.get("/")
    assert home_lead.status_code == 200
    assert f"/tasks/{pending_id}#action" in home_lead.text
    assert "指定经办人" in home_lead.text
    lead_data = workflow.home_data(conn, workflow.user_context(conn, "liqiang"))
    pending = [d for d in lead_data["todo"] if d["stage"] == "pending_assign"]
    assert pending and all(d["stage"] == "pending_assign" for d in pending)
    assert all(d["my_action"]["label"] == "指定经办人" for d in pending)
    logout(client)


def test_admin_empty_and_error_states_mention_pending_assign(client, conn):
    created = _pending(conn)
    login(client, "zhangwei")
    # 管理员待办含待派发，因此用筛选制造空列表，同时保留待派发存量
    empty_home = client.get("/", params={"type_id": 3, "tab": "todo"})
    assert empty_home.status_code == 200
    assert "当前筛选条件下没有事项" in empty_home.text
    assert "待指定经办人" in empty_home.text
    assert "/ledger?stage=pending_assign" in empty_home.text

    empty_ledger = client.get("/ledger", params={"q": " definitely-no-such-task "})
    assert empty_ledger.status_code == 200
    assert "没有符合条件的事项" in empty_ledger.text
    assert "待指定经办人" in empty_ledger.text
    assert "/tasks/new" in empty_ledger.text

    missing = client.get("/tasks/99999")
    assert missing.status_code == 404
    assert "待指定经办人" in missing.text
    assert str(workflow.pending_assign_count(conn, workflow.user_context(conn, "zhangwei"))) in missing.text
    assert created["id"]


def test_close_reject_opens_fill_in_close_mode(client, conn):
    t = workflow.create_task(conn, "zhangwei", {
        "title": "闭环退回补件", "description": "", "source": "验收",
        "occurred_on": "2026-11-10", "due_on": "2026-11-20",
        "type_id": 1, "owner_dept_id": 11, "helper_dept_ids": [],
    }, notify=False)
    tid = t["id"]
    workflow.apply_action(conn, tid, "liqiang", action="assign", version=1, assignee_id="wangfang", notify=False)
    fid = workflow.create_file(conn, "wangfang", "验收单.txt", "ok".encode("utf-8"), "proof", task_id=tid)["file_id"]
    workflow.apply_action(conn, tid, "wangfang", action="submit_close", version=2, note="申请闭环",
                          file_ids=[fid], notify=False)
    workflow.apply_action(conn, tid, "liqiang", action="reject", version=3, note="证明不完整", notify=False)

    login(client, "wangfang")
    home = client.get("/")
    assert home.status_code == 200
    assert "补充材料" in home.text
    assert f"/tasks/{tid}/fill?mode=close" in home.text
    assert f'href="/tasks/{tid}/fill"' not in home.text

    inferred = client.get(f"/tasks/{tid}/fill")
    assert inferred.status_code == 200
    assert "证明附件" in inferred.text and "完成说明" in inferred.text
    assert "提交闭环申请" in inferred.text

    close_page = client.get(f"/tasks/{tid}/fill", params={"mode": "close"})
    assert close_page.status_code == 200 and "提交闭环申请" in close_page.text

    detail = client.get(f"/tasks/{tid}")
    assert detail.status_code == 200
    assert f"/tasks/{tid}/fill?mode=close" in detail.text

    logout(client)
    login(client, "liqiang")
    # 进度退回仍走日常填报
    t2 = workflow.create_task(conn, "zhangwei", {
        "title": "进度退回补说明", "description": "", "source": "验收",
        "occurred_on": "2026-11-10", "due_on": "2026-11-21",
        "type_id": 1, "owner_dept_id": 11, "helper_dept_ids": [],
    }, notify=False)
    workflow.apply_action(conn, t2["id"], "liqiang", action="assign", version=1, assignee_id="wangfang", notify=False)
    workflow.apply_action(conn, t2["id"], "wangfang", action="report", version=2, note="进度说明", notify=False)
    workflow.apply_action(conn, t2["id"], "liqiang", action="reject", version=3, note="进度不实", notify=False)

    logout(client)
    login(client, "wangfang")
    home2 = client.get("/")
    assert f"/tasks/{t2['id']}/fill?mode=progress" in home2.text
    progress_page = client.get(f"/tasks/{t2['id']}/fill")
    assert progress_page.status_code == 200
    assert "进度说明" in progress_page.text and "提交进度" in progress_page.text


def test_logout_clears_session_from_nav(client, demo_db):
    login(client, "zhangwei")
    home = client.get("/")
    assert 'href="/logout"' in home.text
    r = client.get("/logout", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/login"
    again = client.get("/", follow_redirects=False)
    assert again.status_code == 302
