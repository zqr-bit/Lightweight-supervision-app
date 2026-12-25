"""待办消息按动作落到填写 / 审核 / 统计页；鉴权仍由后端页面判定。"""

from __future__ import annotations

import json
from urllib.parse import quote, unquote

from conftest import dt, login, logout
from app import config, jobs, workflow


def _make_task(conn, **overrides) -> dict:
    data = {
        "title": "消息落地页核对事项",
        "description": "",
        "source": "月度经营分析会纪要",
        "occurred_on": "2026-11-10",
        "due_on": "2026-11-20",
        "type_id": 2,
        "owner_dept_id": 11,
        "helper_dept_ids": [],
    }
    data.update(overrides)
    return workflow.create_task(conn, "zhangwei", data, now=dt(2026, 11, 10, 9, 10))


def _notes(conn, tid, kind=None, recipient=None):
    sql = "SELECT * FROM notifications WHERE task_id = ?"
    params: list = [tid]
    if kind:
        sql += " AND kind = ?"
        params.append(kind)
    if recipient:
        sql += " AND recipient_id = ?"
        params.append(recipient)
    return [dict(r) for r in conn.execute(sql + " ORDER BY id", params).fetchall()]


def _one(conn, tid, kind, recipient):
    rows = _notes(conn, tid, kind, recipient)
    assert rows, f"missing {kind} for {recipient}"
    return rows[-1]


def _path_of(link: str) -> str:
    assert link.startswith(config.BASE_URL)
    return link[len(config.BASE_URL):]


def test_workflow_todo_messages_land_on_fill_review_or_stats(conn):
    t = _make_task(conn)
    tid = t["id"]

    assign_todo = _one(conn, tid, "assign_todo", "liqiang")
    assert _path_of(assign_todo["link"]) == f"/tasks/{tid}"
    assert assign_todo["link"] in assign_todo["content"]

    workflow.apply_action(conn, tid, "liqiang", action="assign", version=1,
                          assignee_id="wangfang", now=dt(2026, 11, 11, 9, 40))
    assigned = _one(conn, tid, "assigned", "wangfang")
    assert _path_of(assigned["link"]) == f"/tasks/{tid}/fill?mode=progress"
    assert assigned["link"] in assigned["content"]

    v = workflow.get_task_row_or_404(conn, tid)["version"]
    workflow.apply_action(conn, tid, "wangfang", action="report", version=v,
                          note="已核对完毕。", now=dt(2026, 11, 13, 14, 30))
    progress_todo = _one(conn, tid, "progress_todo", "liqiang")
    assert _path_of(progress_todo["link"]) == f"/tasks/{tid}/review"
    assert progress_todo["link"] in progress_todo["content"]

    v = workflow.get_task_row_or_404(conn, tid)["version"]
    workflow.apply_action(conn, tid, "liqiang", action="reject", version=v,
                          note="进度说明不完整", now=dt(2026, 11, 13, 17, 0))
    rejected_progress = _one(conn, tid, "rejected", "wangfang")
    assert _path_of(rejected_progress["link"]) == f"/tasks/{tid}/fill?mode=progress"

    v = workflow.get_task_row_or_404(conn, tid)["version"]
    workflow.apply_action(conn, tid, "wangfang", action="report", version=v,
                          note="已补充差异原因。", now=dt(2026, 11, 14, 14, 0))
    v = workflow.get_task_row_or_404(conn, tid)["version"]
    workflow.apply_action(conn, tid, "liqiang", action="confirm_progress", version=v,
                          now=dt(2026, 11, 14, 16, 10))
    confirmed = _one(conn, tid, "progress_confirmed", "wangfang")
    assert _path_of(confirmed["link"]) == f"/tasks/{tid}/fill?mode=progress"

    fid = workflow.create_file(conn, "wangfang", "验收单.txt", b"proof", "proof", task_id=tid)["file_id"]
    v = workflow.get_task_row_or_404(conn, tid)["version"]
    workflow.apply_action(conn, tid, "wangfang", action="submit_close", version=v, note="申请闭环",
                          file_ids=[fid], now=dt(2026, 11, 15, 10, 0))
    dept_todo = _one(conn, tid, "dept_review_todo", "liqiang")
    assert _path_of(dept_todo["link"]) == f"/tasks/{tid}/review"

    v = workflow.get_task_row_or_404(conn, tid)["version"]
    workflow.apply_action(conn, tid, "liqiang", action="reject", version=v,
                          note="证明材料不足", now=dt(2026, 11, 15, 11, 0))
    rejected_close = _one(conn, tid, "rejected", "wangfang")
    assert _path_of(rejected_close["link"]) == f"/tasks/{tid}/fill?mode=close"

    fid2 = workflow.create_file(conn, "wangfang", "验收单2.txt", b"proof2", "proof", task_id=tid)["file_id"]
    v = workflow.get_task_row_or_404(conn, tid)["version"]
    workflow.apply_action(conn, tid, "wangfang", action="submit_close", version=v, note="再次申请闭环",
                          file_ids=[fid2], now=dt(2026, 11, 15, 12, 0))
    v = workflow.get_task_row_or_404(conn, tid)["version"]
    workflow.apply_action(conn, tid, "liqiang", action="approve_dept", version=v,
                          now=dt(2026, 11, 16, 12, 0))
    final_todo = _one(conn, tid, "final_review_todo", "zhangwei")
    assert _path_of(final_todo["link"]) == f"/tasks/{tid}/review"

    v = workflow.get_task_row_or_404(conn, tid)["version"]
    workflow.apply_action(conn, tid, "zhangwei", action="approve_final", version=v,
                          now=dt(2026, 11, 18, 17, 0))
    closed_lead = _one(conn, tid, "closed_notice", "liqiang")
    closed_staff = _one(conn, tid, "closed_notice", "wangfang")
    # 负责人可看统计；普通经办人无统计权限，落到详情以免误导
    assert _path_of(closed_lead["link"]) == "/stats"
    assert _path_of(closed_staff["link"]) == f"/tasks/{tid}"
    assert closed_lead["link"] in closed_lead["content"]
    assert closed_staff["link"] in closed_staff["content"]


def test_reminders_use_per_recipient_landing_pages(conn):
    t = _make_task(conn, due_on="2026-11-20")
    tid = t["id"]
    workflow.apply_action(conn, tid, "liqiang", action="assign", version=1,
                          assignee_id="wangfang", now=dt(2026, 11, 11, 9, 40), notify=False)

    jobs.generate_reminders(conn, now=dt(2026, 11, 17, 10, 0))
    working = _notes(conn, tid, "remind_upcoming")
    by_user = {n["recipient_id"]: n for n in working}
    assert _path_of(by_user["wangfang"]["link"]) == f"/tasks/{tid}/fill?mode=progress"
    assert _path_of(by_user["liqiang"]["link"]) == f"/tasks/{tid}"
    assert by_user["wangfang"]["link"] in by_user["wangfang"]["content"]

    t2 = _make_task(conn, title="待确认进度提醒落地", due_on="2026-11-20")
    tid2 = t2["id"]
    workflow.apply_action(conn, tid2, "liqiang", action="assign", version=1,
                          assignee_id="wangfang", now=dt(2026, 11, 11, 9, 40), notify=False)
    v = workflow.get_task_row_or_404(conn, tid2)["version"]
    workflow.apply_action(conn, tid2, "wangfang", action="report", version=v,
                          note="推进中", now=dt(2026, 11, 17, 11, 0), notify=False)
    jobs.generate_reminders(conn, now=dt(2026, 11, 18, 10, 0))
    review_notes = [n for n in _notes(conn, tid2) if n["kind"].startswith("remind_")
                    and n["recipient_id"] == "liqiang"]
    assert review_notes
    assert all(_path_of(n["link"]) == f"/tasks/{tid2}/review" for n in review_notes)

    t3 = _make_task(conn, title="待复核提醒落地", due_on="2026-11-20")
    tid3 = t3["id"]
    workflow.apply_action(conn, tid3, "liqiang", action="assign", version=1,
                          assignee_id="wangfang", now=dt(2026, 11, 11, 9, 40), notify=False)
    v = workflow.get_task_row_or_404(conn, tid3)["version"]
    workflow.apply_action(conn, tid3, "wangfang", action="report", version=v,
                          note="推进中", now=dt(2026, 11, 12, 11, 0), notify=False)
    v = workflow.get_task_row_or_404(conn, tid3)["version"]
    workflow.apply_action(conn, tid3, "liqiang", action="confirm_progress", version=v,
                          now=dt(2026, 11, 12, 12, 0), notify=False)
    fid = workflow.create_file(conn, "wangfang", "验收单.txt", b"proof", "proof", task_id=tid3)["file_id"]
    v = workflow.get_task_row_or_404(conn, tid3)["version"]
    workflow.apply_action(conn, tid3, "wangfang", action="submit_close", version=v, note="完成",
                          file_ids=[fid], now=dt(2026, 11, 12, 13, 0), notify=False)
    v = workflow.get_task_row_or_404(conn, tid3)["version"]
    workflow.apply_action(conn, tid3, "liqiang", action="approve_dept", version=v,
                          now=dt(2026, 11, 12, 14, 0), notify=False)
    jobs.generate_reminders(conn, now=dt(2026, 11, 21, 10, 0))
    overdue = _notes(conn, tid3, "remind_overdue")
    admin = [n for n in overdue if n["recipient_id"] == "zhangwei"]
    staff = [n for n in overdue if n["recipient_id"] == "wangfang"]
    assert admin and all(_path_of(n["link"]) == f"/tasks/{tid3}/review" for n in admin)
    assert staff and all(_path_of(n["link"]) == f"/tasks/{tid3}" for n in staff)


def test_mock_message_log_records_same_landing_urls(conn):
    t = _make_task(conn)
    tid = t["id"]
    # 每一步动作后及时派发，避免待办通知因阶段推进而过期作废
    jobs.dispatch_pending(conn, now=dt(2026, 11, 11, 9, 35))
    workflow.apply_action(conn, tid, "liqiang", action="assign", version=1,
                          assignee_id="wangfang", now=dt(2026, 11, 11, 9, 40))
    jobs.dispatch_pending(conn, now=dt(2026, 11, 11, 9, 41))
    v = workflow.get_task_row_or_404(conn, tid)["version"]
    workflow.apply_action(conn, tid, "wangfang", action="report", version=v,
                          note="已填报", now=dt(2026, 11, 13, 14, 30))

    jobs.dispatch_pending(conn, now=dt(2026, 11, 13, 14, 31))
    notes = _notes(conn, tid)
    assert notes and all(n["status"] == "sent" for n in notes)

    lines = config.MESSAGE_LOG_PATH.read_text(encoding="utf-8").strip().splitlines()
    recs = [json.loads(line) for line in lines]
    logged = {(r["userid"], r["kind"], r["link"]) for r in recs if r["task_id"] == tid}
    expected = {(n["recipient_id"], n["kind"], n["link"]) for n in notes}
    assert expected <= logged
    for rec in recs:
        if rec["task_id"] == tid:
            assert rec["link"] in rec["content"]
            assert rec["simulated"] is True

    kinds_links = {(n["kind"], n["recipient_id"]): _path_of(n["link"]) for n in notes}
    assert kinds_links[("assigned", "wangfang")] == f"/tasks/{tid}/fill?mode=progress"
    assert kinds_links[("progress_todo", "liqiang")] == f"/tasks/{tid}/review"


def test_landing_urls_keep_backend_auth_after_login(client, conn):
    t = _make_task(conn)
    tid = t["id"]
    workflow.apply_action(conn, tid, "liqiang", action="assign", version=1,
                          assignee_id="wangfang", now=dt(2026, 11, 11, 9, 40))
    fill_path = f"/tasks/{tid}/fill?mode=progress"
    review_path = f"/tasks/{tid}/review"

    # 未登录打开消息落地页：保留 next，开发环境再落到模拟登录
    r = client.get(fill_path, follow_redirects=False)
    assert r.status_code == 302
    loc = r.headers["location"]
    assert loc.startswith("/auth/wecom/login?next=")
    assert fill_path.split("?")[0] in unquote(loc)

    r = client.get("/stats", follow_redirects=False)
    assert r.status_code == 302 and "/stats" in unquote(r.headers["location"])

    # 推进中：填写页由后端鉴权
    login(client, "sunhao", next_url=fill_path)
    r = client.get(fill_path)
    assert r.status_code == 403

    logout(client)
    login(client, "liqiang")
    r = client.get(fill_path)
    assert r.status_code == 403 and "仅该事项的经办人可填报" in r.text

    logout(client)
    login(client, "wangfang")
    assert client.get(fill_path).status_code == 200
    r = client.get("/stats")
    assert r.status_code == 403 and "统计分析" in r.text

    v = workflow.get_task_row_or_404(conn, tid)["version"]
    workflow.apply_action(conn, tid, "wangfang", action="report", version=v,
                          note="已填报", now=dt(2026, 11, 13, 14, 30))

    logout(client)
    r = client.get(review_path, follow_redirects=False)
    assert r.status_code == 302 and review_path in unquote(r.headers["location"])

    login(client, "wangfang")
    r = client.get(review_path)
    assert r.status_code == 403 and "仅主办部门负责人可审核" in r.text

    logout(client)
    login(client, "liqiang")
    assert client.get(review_path).status_code == 200

    logout(client)
    login(client, "zhangwei")
    assert client.get("/stats").status_code == 200

    # 登录 next 允许填写 / 审核 / 统计落地路径
    logout(client)
    r = client.post("/login", data={"userid": "wangfang", "next": fill_path}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == fill_path
    logout(client)
    r = client.post("/login", data={"userid": "liqiang", "next": review_path}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == review_path
    logout(client)
    r = client.post("/login", data={"userid": "zhangwei", "next": "/stats"}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/stats"

    # 开发环境未配企微时，授权入口把落地页带到模拟登录
    r = client.get("/auth/wecom/login", params={"next": fill_path}, follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/login?next=" + quote(fill_path)
