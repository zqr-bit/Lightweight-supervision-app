"""提醒任务测试：周期/临期/逾期规则、去重、模拟发送、失败退避重试、销号即停、生产环境行为。"""

from __future__ import annotations

import json

import pytest

from conftest import dt
from app import config, jobs, workflow, wecom


def _task(conn, *, due="2026-11-20", type_id=1, assign=True, created=(2026, 11, 2, 9, 0)) -> int:
    """周度类型（每周一 09:00 · 提前 3 天预警 · 逾期每 1 天提醒），默认 2026-11-02（周一）建单。"""
    t = workflow.create_task(conn, "zhangwei", {
        "title": "周例会督办事项", "description": "", "source": "周度工作例会纪要",
        "occurred_on": "2026-11-01", "due_on": due, "type_id": type_id,
        "owner_dept_id": 11, "helper_dept_ids": [],
    }, now=dt(*created), notify=False)
    tid = t["id"]
    if assign:
        workflow.apply_action(conn, tid, "liqiang", action="assign", version=1, assignee_id="wangfang",
                              now=dt(*created), notify=False)
    return tid


def _notes(conn, tid=None):
    sql = "SELECT * FROM notifications"
    params: tuple = ()
    if tid is not None:
        sql += " WHERE task_id = ?"
        params = (tid,)
    return [dict(r) for r in conn.execute(sql + " ORDER BY id", params).fetchall()]


def test_regular_upcoming_overdue_schedule_and_dedup(conn):
    tid = _task(conn, due="2026-11-20")
    # 建单/派发动作本身不产生通知（notify=False）
    assert _notes(conn, tid) == []

    # 1) 11-10（周二）10:00：生成 11-09（周一）09:00 的周期提醒 → 经办人 + 审核人
    g1 = jobs.generate_reminders(conn, now=dt(2026, 11, 10, 10, 0))
    assert g1 == {"planned": 2, "scanned": 1}
    notes = _notes(conn, tid)
    assert sorted(n["recipient_id"] for n in notes) == ["liqiang", "wangfang"]
    assert all(n["kind"] == "remind_regular" and n["status"] == "pending" for n in notes)
    assert all("202611090900" in n["dedup_key"] for n in notes)
    assert all("/tasks/" + str(tid) in n["link"] for n in notes)
    assert all("请按期填报工作进展" in n["content"] for n in notes)

    # 同一时刻重复执行：去重，不重复生成
    assert jobs.generate_reminders(conn, now=dt(2026, 11, 10, 10, 5))["planned"] == 0

    # 2) 11-17（周二）09:30：新一期周期提醒（11-16）+ 临期预警（11-17 09:00，距到期 3 天）
    g2 = jobs.generate_reminders(conn, now=dt(2026, 11, 17, 9, 30))
    assert g2["planned"] == 4
    kinds = [n["kind"] for n in _notes(conn, tid)]
    assert kinds.count("remind_regular") == 4 and kinds.count("remind_upcoming") == 2
    upcoming = [n for n in _notes(conn, tid) if n["kind"] == "remind_upcoming"]
    assert all("临期预警" in n["content"] and "剩余 3 天" in n["content"] for n in upcoming)
    assert all(n["dedup_key"].endswith(":2026-11-20") for n in upcoming)

    # 临期预警只发一次
    assert jobs.generate_reminders(conn, now=dt(2026, 11, 18, 10, 0))["planned"] == 0

    # 3) 11-21（周六）10:00：逾期 1 天 → 逾期提醒（11-21 09:00 档）
    g3 = jobs.generate_reminders(conn, now=dt(2026, 11, 21, 10, 0))
    assert g3["planned"] == 2
    overdue = [n for n in _notes(conn, tid) if n["kind"] == "remind_overdue"]
    assert len(overdue) == 2
    assert all("逾期提醒" in n["content"] and "已逾期 1 天" in n["content"] for n in overdue)
    assert all(n["dedup_key"].endswith(":2026-11-21") for n in overdue)

    # 同一天再次执行不重复
    assert jobs.generate_reminders(conn, now=dt(2026, 11, 21, 18, 0))["planned"] == 0

    # 4) 11-22 09:00：逾期 2 天 → 新一档逾期提醒
    assert jobs.generate_reminders(conn, now=dt(2026, 11, 22, 9, 0))["planned"] == 2
    assert len([n for n in _notes(conn, tid) if n["kind"] == "remind_overdue"]) == 4


def test_pending_assign_only_notifies_reviewer(conn):
    tid = _task(conn, due="2026-11-20", assign=False)
    g = jobs.generate_reminders(conn, now=dt(2026, 11, 17, 10, 0))
    # 待指派：周期提醒和临期预警都只发给审核人（负责人）
    notes = _notes(conn, tid)
    assert {n["recipient_id"] for n in notes} == {"liqiang"}
    assert g["planned"] == 2
    regular = [n for n in notes if n["kind"] == "remind_regular"][0]
    assert "请尽快指定经办人" in regular["content"]
    upcoming = [n for n in notes if n["kind"] == "remind_upcoming"][0]
    assert "临期预警" in upcoming["content"]


def test_overdue_interval_rule(conn):
    # 自定义类型：每 60 天 09:00 · 提前 7 天 · 逾期每 3 天（周期提醒在 60 天内不会触发，便于单独验证逾期档位）
    custom = workflow.create_task_type(conn, "zhangwei", {
        "name": "专项督办", "active": True,
        "reminder_json": {"period": "interval", "every_days": 60, "time": "09:00",
                          "lead_days": 7, "overdue_every_days": 3},
    })
    tid = _task(conn, due="2026-11-20", type_id=custom["id"], created=(2026, 11, 2, 9, 0))
    # 11-21：逾期 1 天 → n = 1//3 = 0 → 不提醒
    g = jobs.generate_reminders(conn, now=dt(2026, 11, 21, 10, 0))
    assert g["planned"] == 0
    # 11-23：逾期 3 天 → n = 1 → 档位 11-23 09:00
    g = jobs.generate_reminders(conn, now=dt(2026, 11, 23, 10, 0))
    assert g["planned"] == 2
    overdue = [n for n in _notes(conn, tid) if n["kind"] == "remind_overdue"]
    assert all(n["dedup_key"].endswith(":2026-11-23") for n in overdue)
    assert all("已逾期 3 天" in n["content"] for n in overdue)
    # 11-24、11-25 不处于新的档位
    assert jobs.generate_reminders(conn, now=dt(2026, 11, 24, 10, 0))["planned"] == 0
    assert jobs.generate_reminders(conn, now=dt(2026, 11, 25, 10, 0))["planned"] == 0
    # 11-26：逾期 6 天 → 下一档 11-26
    assert jobs.generate_reminders(conn, now=dt(2026, 11, 26, 10, 0))["planned"] == 2


def test_dispatch_mock_sends_and_writes_log(conn):
    tid = _task(conn, due="2026-11-20")
    jobs.generate_reminders(conn, now=dt(2026, 11, 10, 10, 0))
    res = jobs.dispatch_pending(conn, now=dt(2026, 11, 10, 10, 1))
    assert res == {"sent": 2, "failed": 0, "cancelled": 0, "skipped": 0, "provider": "mock"}

    notes = _notes(conn, tid)
    assert all(n["status"] == "sent" and n["last_error"] == "mock" and n["attempts"] == 1 for n in notes)
    assert all(n["sent_at"] == "2026-11-10T10:01:00+08:00" for n in notes)

    # 本地模拟消息日志：每发送一条写一行 JSON
    lines = config.MESSAGE_LOG_PATH.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    recs = [json.loads(l) for l in lines]
    rec = recs[0]
    assert rec["simulated"] is True and rec["kind"] == "remind_regular" and rec["task_id"] == tid
    by_user = {r["userid"]: r for r in recs}
    assert set(by_user) == {"wangfang", "liqiang"}
    # 推进中：经办人落到填写页，审核人仍看详情（指定/跟进不在审核页）
    assert by_user["wangfang"]["link"].endswith(f"/tasks/{tid}/fill?mode=progress")
    assert by_user["liqiang"]["link"].endswith(f"/tasks/{tid}")
    assert by_user["wangfang"]["link"] in by_user["wangfang"]["content"]
    assert by_user["liqiang"]["link"] in by_user["liqiang"]["content"]

    # 已发送的不再重复发送
    assert jobs.dispatch_pending(conn, now=dt(2026, 11, 10, 10, 30)) == {
        "sent": 0, "failed": 0, "cancelled": 0, "skipped": 0, "provider": "mock"}


def test_close_cancels_pending_reminders(conn):
    tid = _task(conn, due="2026-11-20")
    jobs.generate_reminders(conn, now=dt(2026, 11, 10, 10, 0))
    assert all(n["status"] == "pending" for n in _notes(conn, tid))

    # 走完整流程销号（notify=False：不产生流程消息，只验证提醒被取消）
    v = workflow.get_task_row_or_404(conn, tid)["version"]
    v = workflow.apply_action(conn, tid, "wangfang", action="report", version=v, note="推进中", notify=False)["version"]
    v = workflow.apply_action(conn, tid, "liqiang", action="confirm_progress", version=v, notify=False)["version"]
    f = workflow.create_file(conn, "wangfang", "验收单.txt", b"proof", "proof", task_id=tid)
    v = workflow.apply_action(conn, tid, "wangfang", action="submit_close", version=v, note="完成",
                              file_ids=[f["file_id"]], notify=False)["version"]
    v = workflow.apply_action(conn, tid, "liqiang", action="approve_dept", version=v, notify=False)["version"]
    workflow.apply_action(conn, tid, "zhangwei", action="approve_final", version=v, notify=False,
                          now=dt(2026, 11, 12, 10, 0))

    notes = _notes(conn, tid)
    assert all(n["status"] == "cancelled" and n["last_error"] ==
               ("stage_changed" if n["kind"] == "remind_regular" else "task_closed") for n in notes)

    # 已销号事项不再生成任何提醒
    assert jobs.generate_reminders(conn, now=dt(2026, 11, 25, 10, 0))["planned"] == 0
    assert jobs.dispatch_pending(conn, now=dt(2026, 11, 25, 10, 0))["sent"] == 0

    # 发送前复查：生成提醒后事项被销号（模拟其他路径关闭）→ 发送时置为 cancelled
    tid2 = _task(conn, due="2026-11-20")
    jobs.generate_reminders(conn, now=dt(2026, 11, 10, 10, 0))
    conn.execute("UPDATE tasks SET stage = 'closed', closed_at = '2026-11-10T10:00:00+08:00' WHERE id = ?", (tid2,))
    res = jobs.dispatch_pending(conn, now=dt(2026, 11, 10, 10, 5))
    assert res["cancelled"] == 2 and res["sent"] == 0
    assert all(n["status"] == "cancelled" and n["last_error"] == "task_closed" for n in _notes(conn, tid2))


def test_failure_backoff_and_retry(conn, monkeypatch):
    tid = _task(conn, due="2026-11-20")
    jobs.generate_reminders(conn, now=dt(2026, 11, 10, 10, 0))

    # 已配置企业微信，但发送失败
    monkeypatch.setattr(wecom, "is_configured", lambda: True)
    calls = {"n": 0}

    def boom(userid, content):
        calls["n"] += 1
        raise wecom.WecomError("企业微信接口网络错误：timeout")

    monkeypatch.setattr(wecom, "send_text", boom)
    t0 = dt(2026, 11, 10, 10, 1)
    res = jobs.dispatch_pending(conn, now=t0)
    assert res == {"sent": 0, "failed": 2, "cancelled": 0, "skipped": 0, "provider": "wecom"}
    notes = _notes(conn, tid)
    assert all(n["status"] == "failed" and n["attempts"] == 1 for n in notes)
    assert all("timeout" in n["last_error"] for n in notes)
    assert all(n["next_try_at"] == "2026-11-10T10:02:00+08:00" for n in notes)  # 60s 后重试

    # 退避期内（10:01:30 < 10:02:00）不重试、不再调用发送接口
    res = jobs.dispatch_pending(conn, now=dt(2026, 11, 10, 10, 1).replace(second=30))
    assert res["sent"] == 0 and res["failed"] == 0 and res["skipped"] == 0
    assert calls["n"] == 2

    # 退避到期再次失败：attempts=2，下次退避 120 秒
    t1 = dt(2026, 11, 10, 10, 2)
    res = jobs.dispatch_pending(conn, now=t1)
    assert res["failed"] == 2
    notes = _notes(conn, tid)
    assert all(n["attempts"] == 2 and n["next_try_at"] == "2026-11-10T10:04:00+08:00" for n in notes)

    # 恢复后重试成功
    sent = []
    monkeypatch.setattr(wecom, "send_text", lambda userid, content: sent.append((userid, content)))
    res = jobs.dispatch_pending(conn, now=dt(2026, 11, 10, 10, 4))
    assert res == {"sent": 2, "failed": 0, "cancelled": 0, "skipped": 0, "provider": "wecom"}
    assert len(sent) == 2
    notes = _notes(conn, tid)
    assert all(n["status"] == "sent" and n["attempts"] == 3 and n["next_try_at"] is None
               and n["last_error"] == "" for n in notes)


def test_prod_mode_without_wecom_marks_failed(conn, monkeypatch):
    tid = _task(conn, due="2026-11-20")
    jobs.generate_reminders(conn, now=dt(2026, 11, 10, 10, 0))
    monkeypatch.setattr(config, "DEV_MODE", False)
    monkeypatch.setattr(wecom, "is_configured", lambda: False)
    res = jobs.dispatch_pending(conn, now=dt(2026, 11, 10, 10, 1))
    assert res["failed"] == 2 and res["sent"] == 0 and res["provider"] == "none"
    notes = _notes(conn, tid)
    assert all(n["status"] == "failed" and "未配置企业微信应用" in n["last_error"] for n in notes)
    assert not config.MESSAGE_LOG_PATH.exists()  # 生产环境不会写模拟消息日志


def test_run_reminders_entrypoint(conn):
    tid = _task(conn, due="2026-11-20")
    result = jobs.run_reminders(now=dt(2026, 11, 10, 10, 0))
    assert result["now"] == "2026-11-10T10:00:00+08:00"
    assert result["provider"] == "mock"
    assert result["scanned"] >= 1 and result["planned"] == 2 and result["sent"] == 2
    assert result["failed"] == 0 and result["cancelled"] == 0
    notes = _notes(conn, tid)
    assert len(notes) == 2 and all(n["status"] == "sent" for n in notes)


def test_final_review_due_overdue_goes_to_admins(conn):
    tid = _task(conn, due="2026-11-20")
    v = workflow.get_task_row_or_404(conn, tid)["version"]
    v = workflow.apply_action(conn, tid, "wangfang", action="report", version=v, note="推进中", notify=False)["version"]
    v = workflow.apply_action(conn, tid, "liqiang", action="confirm_progress", version=v, notify=False)["version"]
    f = workflow.create_file(conn, "wangfang", "验收单.txt", b"proof", "proof", task_id=tid)
    v = workflow.apply_action(conn, tid, "wangfang", action="submit_close", version=v, note="完成",
                              file_ids=[f["file_id"]], notify=False)["version"]
    workflow.apply_action(conn, tid, "liqiang", action="approve_dept", version=v, notify=False)
    jobs.generate_reminders(conn, now=dt(2026, 11, 17, 10, 0))
    upcoming = [n for n in _notes(conn, tid) if n["kind"] == "remind_upcoming"]
    assert upcoming
    assert {"zhangwei", "wangfang", "liqiang"} <= {n["recipient_id"] for n in upcoming}
    jobs.generate_reminders(conn, now=dt(2026, 11, 21, 10, 0))
    overdue = [n for n in _notes(conn, tid) if n["kind"] == "remind_overdue"]
    assert {"zhangwei", "wangfang", "liqiang"} <= {n["recipient_id"] for n in overdue}


def test_cancel_cmd_never_runs_for_closed_and_repeatable(conn):
    # 连续两次 run_reminders：第二次既不再生成也不重发
    _task(conn, due="2026-11-20")
    first = jobs.run_reminders(now=dt(2026, 11, 10, 10, 0))
    second = jobs.run_reminders(now=dt(2026, 11, 10, 10, 5))
    assert first["planned"] == 2 and first["sent"] == 2
    assert second["planned"] == 0 and second["sent"] == 0 and second["failed"] == 0


def test_annual_monthly_followup_and_confirmation(conn):
    tid = _task(conn, type_id=3, due="2027-12-31", created=(2027,1,1,9,0))
    def tick(m,d):
        return jobs.generate_reminders(conn,dt(2027,m,d,9))["planned"]
    assert tick(1,4)==0 and tick(1,5)==2 and tick(1,6)==0
    assert jobs.dispatch_pending(conn,dt(2027,1,6,9))["sent"]==2
    assert tick(1,8)==0 and tick(1,9)==2
    workflow.apply_action(conn,tid,"wangfang",action="report",note="进度",version=2,now=dt(2027,1,10,10),notify=False)
    assert tick(1,11)==1
    assert _notes(conn,tid)[-1]["recipient_id"]=="liqiang"
    workflow.apply_action(conn,tid,"liqiang",action="confirm_progress",version=3,now=dt(2027,1,11,11),notify=False)
    assert tick(1,12)==0
    assert [n["status"] for n in _notes(conn,tid)]==["sent","sent","cancelled","cancelled","cancelled"]
    assert tick(2,5)==2
    workflow.apply_action(conn,tid,"wangfang",action="report",note="已提交",version=4,now=dt(2027,2,6,10),notify=False)
    workflow.apply_action(conn,tid,"liqiang",action="confirm_progress",version=5,now=dt(2027,2,7,11),notify=False)
    assert tick(2,8)==0
    assert tick(3,5)==2
