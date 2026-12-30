"""全分支闭环测试：阶段 × 动作 × 角色矩阵、通知生命周期、退回 / 更正 / 改派 / 转交 / 作废、
统计台账首页口径与页面 / API 关键路径。"""

from __future__ import annotations

from datetime import date

import pytest

from conftest import dt, err, login, logout
from app import config, jobs, workflow

ALL_ACTIONS = [
    "assign", "report", "confirm_progress", "submit_close", "approve_dept", "approve_final",
    "reject", "transfer", "reassign_reviewer", "amend", "cancel",
]
ROLES = ["zhangwei", "liqiang", "wangfang", "chenming", "sunhao", "fengjun"]
TODAY = date(2026, 11, 25)


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

def make_task(conn, *, notify=True, **overrides) -> dict:
    data = {
        "title": "闭环测试事项",
        "description": "用于全分支闭环测试。",
        "source": "2026 年 11 月月度经营分析会纪要",
        "occurred_on": "2026-11-10",
        "due_on": "2026-11-20",
        "type_id": 2,
        "owner_dept_id": 11,  # 工程管理部（负责人李强）
        "helper_dept_ids": [12],
    }
    data.update(overrides)
    now = overrides.pop("now", None) or dt(2026, 11, 10, 9, 10)
    return workflow.create_task(conn, "zhangwei", data, now=now, notify=notify)


def upload_proof(conn, task_id: int, uploader: str, name: str = "验收单.txt") -> int:
    res = workflow.create_file(conn, uploader, name, "验收记录".encode("utf-8"), "proof", task_id=task_id)
    return res["file_id"]


def step(conn, tid: int, actor: str, action: str, when, *, notify: bool = False, **kw) -> dict:
    row = workflow.get_task_row_or_404(conn, tid)
    return workflow.apply_action(conn, tid, actor, action=action, version=row["version"],
                                 now=when, notify=notify, **kw)


def build_task(conn, stage: str, *, notify: bool = False, due_on: str = "2026-11-20",
               owner_dept_id: int = 11, assignee: str = "wangfang", reviewer: str = "liqiang",
               helper_dept_ids=(12,), **overrides) -> int:
    """按标准链路把事项推进到指定阶段（工程管理部：负责人李强、经办人王芳）。"""
    t = make_task(conn, notify=notify, due_on=due_on, owner_dept_id=owner_dept_id,
                  helper_dept_ids=list(helper_dept_ids), **overrides)
    tid = t["id"]
    if stage == "pending_assign":
        return tid
    step(conn, tid, reviewer, "assign", dt(2026, 11, 11, 9, 40), notify=notify, assignee_id=assignee)
    if stage == "working":
        return tid
    step(conn, tid, assignee, "report", dt(2026, 11, 13, 14, 30), notify=notify, note="已完成阶段工作。")
    if stage == "progress_review":
        return tid
    step(conn, tid, reviewer, "confirm_progress", dt(2026, 11, 14, 16, 10), notify=notify, note="请继续推进。")
    fid = upload_proof(conn, tid, assignee)
    step(conn, tid, assignee, "submit_close", dt(2026, 11, 15, 10, 0), notify=notify,
         note="已完成并申请闭环。", file_ids=[fid])
    if stage == "dept_review":
        return tid
    step(conn, tid, reviewer, "approve_dept", dt(2026, 11, 16, 12, 0), notify=notify, note="同意。")
    if stage == "final_review":
        return tid
    step(conn, tid, "zhangwei", "approve_final", dt(2026, 11, 18, 17, 0), notify=notify, note="销号。")
    if stage == "closed":
        return tid
    if stage == "cancelled":
        # 从推进中作废
        t2 = build_task(conn, "working", notify=notify, due_on=due_on, owner_dept_id=owner_dept_id,
                        assignee=assignee, reviewer=reviewer, helper_dept_ids=helper_dept_ids, **overrides)
        step(conn, t2, "zhangwei", "cancel", dt(2026, 11, 12, 10, 0), notify=notify, note="测试作废。")
        return t2
    raise ValueError(stage)


def build_cancelled(conn, *, notify: bool = False, due_on: str = "2026-11-20", **overrides) -> int:
    tid = build_task(conn, "working", notify=notify, due_on=due_on, **overrides)
    step(conn, tid, "zhangwei", "cancel", dt(2026, 11, 12, 10, 0), notify=notify, note="测试作废。")
    return tid


def notes(conn, tid: int, kind: str | None = None) -> list[dict]:
    sql = "SELECT * FROM notifications WHERE task_id = ?"
    params: list = [tid]
    if kind:
        sql += " AND kind = ?"
        params.append(kind)
    return [dict(r) for r in conn.execute(sql + " ORDER BY id", params).fetchall()]


def path_of(link: str) -> str:
    assert link.startswith(config.BASE_URL), link
    return link[len(config.BASE_URL):]


def detail_of(conn, tid: int, uid: str = "zhangwei", today: date = TODAY) -> dict:
    return workflow.get_task_detail(conn, workflow.user_context(conn, uid), tid, today=today)


def active_tasks(conn) -> int:
    return conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"]


# ---------------------------------------------------------------------------
# 1) 阶段 × 动作 × 角色矩阵
# ---------------------------------------------------------------------------

EXPECTED_ALLOWED = {
    "pending_assign": {
        "zhangwei": ["reassign_reviewer", "amend", "cancel"],
        "liqiang": ["assign"],
        "wangfang": [], "chenming": [], "sunhao": [], "fengjun": [],
    },
    "working": {
        "zhangwei": ["reassign_reviewer", "amend", "cancel"],
        "liqiang": [], "wangfang": ["report", "submit_close"],
        "chenming": [], "sunhao": [], "fengjun": [],
    },
    "progress_review": {
        "zhangwei": ["reassign_reviewer", "amend", "cancel"],
        "liqiang": ["confirm_progress", "reject"],
        "wangfang": [], "chenming": [], "sunhao": [], "fengjun": [],
    },
    "dept_review": {
        "zhangwei": ["reassign_reviewer", "amend", "cancel"],
        "liqiang": ["approve_dept", "reject"],
        "wangfang": [], "chenming": [], "sunhao": [], "fengjun": [],
    },
    "final_review": {
        "zhangwei": ["approve_final", "reject", "reassign_reviewer", "amend", "cancel"],
        "liqiang": [], "wangfang": [], "chenming": [], "sunhao": [], "fengjun": [],
    },
    "closed": {r: [] for r in ROLES},
    "cancelled": {r: [] for r in ROLES},
}


def test_allowed_actions_matrix_per_stage_and_role(conn):
    for stage in EXPECTED_ALLOWED:
        tid = build_task(conn, stage)
        row = workflow.get_task_row_or_404(conn, tid)
        assert row["stage"] == stage
        for uid in ROLES:
            user = workflow.user_context(conn, uid)
            assert workflow.allowed_actions(conn, user, row) == EXPECTED_ALLOWED[stage][uid], (stage, uid)


def test_forbidden_actions_rejected_in_order_without_side_effects(conn):
    """不在 allowed_actions 的动作必须被拒绝：角色不符 403，角色符合但阶段不符 409；且不产生任何副作用。"""
    for stage in EXPECTED_ALLOWED:
        tid = build_task(conn, stage)
        row = workflow.get_task_row_or_404(conn, tid)
        before_events = len(workflow.list_events(conn, tid))
        before_notes = len(notes(conn, tid))
        for uid in ROLES:
            user = workflow.user_context(conn, uid)
            allowed = EXPECTED_ALLOWED[stage][uid]
            for action in ALL_ACTIONS:
                if action in allowed:
                    continue
                with pytest.raises(workflow.AppError) as ei:
                    workflow.apply_action(
                        conn, tid, uid, action=action, version=row["version"], note="说明",
                        assignee_id="chenjie", reviewer_id="chenjie", file_ids=[999],
                    )
                expected_status = 409 if workflow._actor_role_ok(user, row, action) else 403
                assert ei.value.status_code == expected_status, (stage, uid, action, err(ei))
                assert ei.value.code == ("STAGE_CONFLICT" if expected_status == 409 else "FORBIDDEN")
        after = workflow.get_task_row_or_404(conn, tid)
        assert (after["stage"], after["version"]) == (stage, row["version"])
        assert len(workflow.list_events(conn, tid)) == before_events
        assert len(notes(conn, tid)) == before_notes


def test_action_entry_validation(conn):
    tid = build_task(conn, "working")
    row = workflow.get_task_row_or_404(conn, tid)
    # 未认证 / 已停用账号
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "ghost", action="report", version=row["version"], note="x")
    assert err(ei) == (401, "UNAUTHENTICATED")
    conn.execute("UPDATE users SET active = 0 WHERE userid = 'zhangqiang'")
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "zhangqiang", action="amend", version=row["version"], payload={"title": "x"})
    assert err(ei) == (401, "UNAUTHENTICATED")
    # 未知动作 / version 非整数在事务前拦截
    for action in ("create", "unknown"):
        with pytest.raises(workflow.AppError) as ei:
            workflow.apply_action(conn, tid, "zhangwei", action=action, version=row["version"])
        assert err(ei) == (422, "VALIDATION_ERROR")
    for bad_version in (None, "2", True, 2.0):
        with pytest.raises(workflow.AppError) as ei:
            workflow.apply_action(conn, tid, "zhangwei", action="amend", version=bad_version, payload={"title": "x"})
        assert err(ei) == (422, "VALIDATION_ERROR")
    # 事项不存在
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, 99999, "zhangwei", action="amend", version=1, payload={"title": "x"})
    assert err(ei) == (404, "TASK_NOT_FOUND")
    # 版本冲突优先于字段校验
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "zhangwei", action="amend", version=row["version"] + 3,
                              payload={"title": ""})
    assert err(ei) == (409, "VERSION_CONFLICT")


# ---------------------------------------------------------------------------
# 2) 主流程通知闭环
# ---------------------------------------------------------------------------

def test_main_flow_notifications_cancel_stale_and_close_out(conn):
    t = make_task(conn, notify=True, now=dt(2026, 11, 10, 9, 10), helper_dept_ids=[])
    tid = t["id"]

    # 建单：审核人收到待指定经办人待办
    ns = notes(conn, tid)
    assert [(n["kind"], n["recipient_id"], n["status"]) for n in ns] == [("assign_todo", "liqiang", "pending")]
    assert path_of(ns[0]["link"]) == f"/tasks/{tid}"

    # 指派：待指派待办作废，经办人收到填报通知
    step(conn, tid, "liqiang", "assign", dt(2026, 11, 11, 9, 40), notify=True, assignee_id="wangfang")
    by_kind = {n["kind"]: n for n in notes(conn, tid)}
    assert by_kind["assign_todo"]["status"] == "cancelled"
    assert by_kind["assign_todo"]["last_error"] == "stage_changed"
    assert by_kind["assigned"]["status"] == "pending"
    assert path_of(by_kind["assigned"]["link"]) == f"/tasks/{tid}/fill?mode=progress"

    # 填报进度：旧指派通知作废，审核人收到进度确认待办
    step(conn, tid, "wangfang", "report", dt(2026, 11, 13, 14, 30), notify=True, note="已完成核对。")
    by_kind = {n["kind"]: n for n in notes(conn, tid)}
    assert by_kind["assigned"]["status"] == "cancelled" and by_kind["assigned"]["last_error"] == "stage_changed"
    assert by_kind["progress_todo"]["status"] == "pending"
    assert by_kind["progress_todo"]["recipient_id"] == "liqiang"
    assert path_of(by_kind["progress_todo"]["link"]) == f"/tasks/{tid}/review"

    # 确认进度：进度待办作废，经办人收到继续推进通知
    step(conn, tid, "liqiang", "confirm_progress", dt(2026, 11, 14, 16, 10), notify=True)
    by_kind = {n["kind"]: n for n in notes(conn, tid)}
    assert by_kind["progress_todo"]["status"] == "cancelled"
    assert by_kind["progress_todo"]["last_error"] == "stage_changed"
    assert by_kind["progress_confirmed"]["status"] == "pending"
    assert path_of(by_kind["progress_confirmed"]["link"]) == f"/tasks/{tid}/fill?mode=progress"

    # 推进中生成临期提醒：经办人落填写页、审核人落详情
    res = jobs.generate_reminders(conn, now=dt(2026, 11, 18, 10, 0))
    assert res["planned"] >= 2
    upcoming = notes(conn, tid, "remind_upcoming")
    assert len(upcoming) == 2
    assert {n["recipient_id"]: path_of(n["link"]) for n in upcoming} == {
        "wangfang": f"/tasks/{tid}/fill?mode=progress",
        "liqiang": f"/tasks/{tid}",
    }

    # 申请闭环：确认进度通知作废，审核人收到闭环审核待办
    fid = upload_proof(conn, tid, "wangfang")
    step(conn, tid, "wangfang", "submit_close", dt(2026, 11, 15, 10, 0), notify=True,
         note="已完成，申请闭环。", file_ids=[fid])
    by_kind = {n["kind"]: n for n in notes(conn, tid)}
    assert by_kind["progress_confirmed"]["status"] == "cancelled"
    assert by_kind["progress_confirmed"]["last_error"] == "stage_changed"
    assert by_kind["dept_review_todo"]["status"] == "pending"
    assert path_of(by_kind["dept_review_todo"]["link"]) == f"/tasks/{tid}/review"
    assert all(n["status"] == "pending" for n in notes(conn, tid, "remind_upcoming"))

    # 部门审核通过：部门审核待办作废，管理员收到复核待办
    step(conn, tid, "liqiang", "approve_dept", dt(2026, 11, 16, 12, 0), notify=True)
    by_kind = {n["kind"]: n for n in notes(conn, tid)}
    assert by_kind["dept_review_todo"]["status"] == "cancelled"
    assert by_kind["final_review_todo"]["status"] == "pending"
    assert by_kind["final_review_todo"]["recipient_id"] == "zhangwei"
    assert path_of(by_kind["final_review_todo"]["link"]) == f"/tasks/{tid}/review"

    # 复核销号：复核待办与未发提醒全部作废，只留下销号通知
    r = step(conn, tid, "zhangwei", "approve_final", dt(2026, 11, 18, 17, 0), notify=True, note="复核通过。")
    assert r["stage"] == "closed" and r["closed_at"] == "2026-11-18T17:00:00+08:00"
    ns = notes(conn, tid)
    assert all(n["status"] in ("pending", "cancelled") for n in ns)
    cancelled_errors = {n["kind"]: n["last_error"] for n in ns if n["status"] == "cancelled"}
    assert cancelled_errors["final_review_todo"] == "task_closed"
    assert cancelled_errors["remind_upcoming"] == "task_closed"
    closed_notes = [n for n in ns if n["kind"] == "closed_notice"]
    assert {(n["recipient_id"], n["status"], path_of(n["link"])) for n in closed_notes} == {
        ("wangfang", "pending", f"/tasks/{tid}"),
        ("liqiang", "pending", "/stats"),
    }

    # 派发后仅销号通知发出；终态后不再生成提醒、不再有新的发送
    disp = jobs.dispatch_pending(conn, now=dt(2026, 11, 18, 17, 5))
    assert disp["sent"] == 2 and disp["failed"] == 0
    ns = notes(conn, tid)
    assert {n["kind"] for n in ns if n["status"] == "sent"} == {"closed_notice"}
    assert all(n["status"] != "pending" for n in notes(conn, tid))
    later = jobs.generate_reminders(conn, now=dt(2026, 11, 25, 10, 0))
    assert later["planned"] == 0 and later["scanned"] == 0
    assert jobs.dispatch_pending(conn, now=dt(2026, 11, 25, 10, 5))["sent"] == 0
    # 终态后所有可查看角色均无动作、详情展示按时关闭；无关人员不可查看
    for uid in ROLES:
        user = workflow.user_context(conn, uid)
        row = workflow.get_task_row_or_404(conn, tid)
        if not workflow.can_view_task(conn, user, row):
            with pytest.raises(workflow.AppError) as ei:
                detail_of(conn, tid, uid)
            assert err(ei) == (403, "FORBIDDEN")
            continue
        d = detail_of(conn, tid, uid)
        assert d["stage"] == "closed" and d["allowed_actions"] == []
        assert d["display_status"] == "on_time_closed"


# ---------------------------------------------------------------------------
# 3) 三处退回与补充重提
# ---------------------------------------------------------------------------

def test_reject_at_progress_then_restart(conn):
    tid = build_task(conn, "working")
    step(conn, tid, "wangfang", "report", dt(2026, 11, 12, 9, 0), notify=True, note="已完成一半。")
    step(conn, tid, "liqiang", "reject", dt(2026, 11, 12, 10, 0), notify=True, note="进度说明缺少差异原因。")
    row = workflow.get_task_row_or_404(conn, tid)
    assert row["stage"] == "working"

    ns = notes(conn, tid)
    by_kind = {n["kind"]: n for n in ns}
    assert by_kind["progress_todo"]["status"] == "cancelled" and by_kind["progress_todo"]["last_error"] == "stage_changed"
    rej = by_kind["rejected"]
    assert rej["status"] == "pending" and rej["recipient_id"] == "wangfang"
    assert path_of(rej["link"]) == f"/tasks/{tid}/fill?mode=progress"
    assert "填报进度被退回：进度说明缺少差异原因。请补充后重新填报。" in rej["content"]

    d = detail_of(conn, tid, "wangfang")
    assert d["reject_pending"] is True
    assert d["latest_reject"]["note"] == "进度说明缺少差异原因。"
    assert d["latest_reject"]["actor_name"] == "李强"
    assert d["latest_reject"]["from_stage"] == "progress_review"
    assert d["fill_mode"] == "progress"
    assert d["my_action"] == {"action": "report", "label": "补充材料",
                              "href": f"/tasks/{tid}/fill?mode=progress", "primary": True}
    assert d["latest_reject_note"] == "进度说明缺少差异原因。"

    wf_home = workflow.home_data(conn, workflow.user_context(conn, "wangfang"), today=TODAY)
    rej_item = [r for r in wf_home["rejects"] if r["id"] == tid][0]
    assert rej_item["action_label"] == "去补充" and rej_item["href"] == f"/tasks/{tid}/fill?mode=progress"
    assert rej_item["note"] == "进度说明缺少差异原因。"
    lq_home = workflow.home_data(conn, workflow.user_context(conn, "liqiang"), today=TODAY)
    lq_rej = [r for r in lq_home["rejects"] if r["id"] == tid][0]
    assert lq_rej["action_label"] == "查看" and lq_rej["href"] == f"/tasks/{tid}"

    # 退回后提醒落地页：经办人仍进填写页
    task = workflow.get_task_row_or_404(conn, tid)
    assert path_of(workflow.notification_link(conn, task, "wangfang", "assigned")) == f"/tasks/{tid}/fill?mode=progress"
    assert path_of(workflow.notification_link(conn, task, "wangfang", "remind_regular")) == f"/tasks/{tid}/fill?mode=progress"

    # 重新填报后退回状态清除
    step(conn, tid, "wangfang", "report", dt(2026, 11, 13, 9, 0), notify=True, note="已补充差异原因。")
    d = detail_of(conn, tid, "wangfang")
    assert d["stage"] == "progress_review"
    assert d["reject_pending"] is False and d["latest_reject"] is None
    assert d["fill_mode"] == "progress"
    wf_home = workflow.home_data(conn, workflow.user_context(conn, "wangfang"), today=TODAY)
    assert all(r["id"] != tid for r in wf_home["rejects"])


def test_reject_at_dept_then_resubmit_close(conn):
    tid = build_task(conn, "dept_review")
    step(conn, tid, "liqiang", "reject", dt(2026, 11, 16, 10, 0), notify=True, note="验收单缺少签字。")
    row = workflow.get_task_row_or_404(conn, tid)
    assert row["stage"] == "working"

    rej = notes(conn, tid, "rejected")[-1]
    assert path_of(rej["link"]) == f"/tasks/{tid}/fill?mode=close"
    assert "闭环材料被退回：验收单缺少签字。请补充后重新提交。" in rej["content"]

    d = detail_of(conn, tid, "wangfang")
    assert d["reject_pending"] is True and d["fill_mode"] == "close"
    assert d["latest_reject"]["from_stage"] == "dept_review"
    assert d["my_action"]["action"] == "submit_close" and d["my_action"]["label"] == "补充材料"
    assert d["my_action"]["href"] == f"/tasks/{tid}/fill?mode=close"

    # 审核阶段退回时，非当前审核人（含管理员）不得在 dept_review 直接退回
    tid2 = build_task(conn, "dept_review")
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid2, "wangfang", "reject", dt(2026, 11, 16, 10, 0), note="越权")
    assert err(ei) == (403, "FORBIDDEN")
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid2, "zhangwei", "reject", dt(2026, 11, 16, 10, 0), note="管理员非本环节审核人")
    assert err(ei) == (403, "FORBIDDEN")
    # 退回原因必填
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid2, "liqiang", "reject", dt(2026, 11, 16, 10, 0), note="   ")
    assert err(ei) == (422, "VALIDATION_ERROR")

    # 补充新附件后重新申请闭环
    fid = upload_proof(conn, tid, "wangfang", "验收单-已签字.txt")
    step(conn, tid, "wangfang", "submit_close", dt(2026, 11, 17, 9, 0), notify=True,
         note="已补充签字版验收单。", file_ids=[fid])
    d = detail_of(conn, tid, "wangfang")
    assert d["stage"] == "dept_review"
    assert d["reject_pending"] is False and d["latest_reject"] is None
    assert d["fill_mode"] == "progress"
    # 旧附件已使用过，不能再次提交
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid, "wangfang", "submit_close", dt(2026, 11, 17, 10, 0), note="重复", file_ids=[fid])
    assert err(ei)[1] in ("STAGE_CONFLICT", "INVALID_ATTACHMENT", "VALIDATION_ERROR")


def test_reject_at_final_review_then_close_again(conn):
    tid = build_task(conn, "final_review")
    # 非管理员不可在复核环节退回
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid, "liqiang", "reject", dt(2026, 11, 17, 9, 0), note="越权")
    assert err(ei) == (403, "FORBIDDEN")
    step(conn, tid, "zhangwei", "reject", dt(2026, 11, 17, 9, 30), notify=True, note="附件扫描不清晰，请重新上传。")
    assert workflow.get_task_row_or_404(conn, tid)["stage"] == "working"

    rej = notes(conn, tid, "rejected")[-1]
    assert path_of(rej["link"]) == f"/tasks/{tid}/fill?mode=close"
    assert "闭环材料被退回：附件扫描不清晰，请重新上传。请补充后重新提交。" in rej["content"]
    d = detail_of(conn, tid, "wangfang")
    assert d["latest_reject"]["from_stage"] == "final_review"
    assert d["fill_mode"] == "close" and d["reject_pending"] is True

    fid = upload_proof(conn, tid, "wangfang", "清晰版验收单.txt")
    step(conn, tid, "wangfang", "submit_close", dt(2026, 11, 17, 11, 0), notify=True, note="已重新上传。", file_ids=[fid])
    step(conn, tid, "liqiang", "approve_dept", dt(2026, 11, 17, 15, 0), notify=True)
    r = step(conn, tid, "zhangwei", "approve_final", dt(2026, 11, 18, 10, 0), notify=True)
    assert r["stage"] == "closed" and r["closed_at"] is not None
    actions = [e["action"] for e in workflow.list_events(conn, tid)]
    assert actions == ["create", "assign", "report", "confirm_progress", "submit_close", "approve_dept",
                       "reject", "submit_close", "approve_dept", "approve_final"]
    d = detail_of(conn, tid, "wangfang")
    assert d["reject_pending"] is False and d["latest_reject"] is None and d["display_status"] == "on_time_closed"


# ---------------------------------------------------------------------------
# 4) 退回状态跨“中性动作”保持
# ---------------------------------------------------------------------------

def test_pending_reject_survives_amend_and_reassign(conn):
    tid = build_task(conn, "dept_review")
    step(conn, tid, "liqiang", "reject", dt(2026, 11, 16, 10, 0), notify=False, note="缺少验收结论。")

    # 仅订正错别字不重启办理，经办人 / 审核人收到更正说明
    step(conn, tid, "zhangwei", "amend", dt(2026, 11, 16, 11, 0), notify=True,
         payload={"title": "闭环测试事宜", "correction_only":True}, note="订正标题")
    amended = notes(conn, tid, "task_amended")
    assert {(n["recipient_id"], path_of(n["link"])) for n in amended} == {
        ("liqiang", f"/tasks/{tid}"),
        ("wangfang", f"/tasks/{tid}/fill?mode=close"),
    }
    d = detail_of(conn, tid, "wangfang")
    assert d["title"] == "闭环测试事宜"
    assert d["stage"] == "working" and d["reject_pending"] is True
    assert d["latest_reject"]["note"] == "缺少验收结论。"
    assert d["fill_mode"] == "close"
    assert d["my_action"]["label"] == "补充材料" and d["my_action"]["href"] == f"/tasks/{tid}/fill?mode=close"
    # 首页仍展示退回原因与“补充材料”
    wf_home = workflow.home_data(conn, workflow.user_context(conn, "wangfang"), today=TODAY)
    assert any(r["id"] == tid and r["note"] == "缺少验收结论。" for r in wf_home["rejects"])
    todo_item = [x for x in wf_home["todo"] if x["id"] == tid][0]
    assert todo_item["reject_pending"] is True and todo_item["latest_reject_note"] == "缺少验收结论。"
    assert todo_item["my_action"]["label"] == "补充材料"

    # 管理员改派审核人：退回状态仍在，新审核人可查看，经办人默认仍进闭环补充页
    step(conn, tid, "zhangwei", "reassign_reviewer", dt(2026, 11, 16, 12, 0), notify=True, reviewer_id="chenjie")
    row = workflow.get_task_row_or_404(conn, tid)
    assert row["reviewer_id"] == "chenjie" and row["stage"] == "working"
    d = detail_of(conn, tid, "wangfang")
    assert d["reject_pending"] is True and d["fill_mode"] == "close"
    assert path_of(workflow.notification_link(conn, row, "wangfang", "rejected")) == f"/tasks/{tid}/fill?mode=close"
    # 新审核人收到改派通知，可查看详情
    ra = [n for n in notes(conn, tid, "reviewer_reassigned") if n["recipient_id"] == "chenjie"][-1]
    assert path_of(ra["link"]) == f"/tasks/{tid}"
    dc = detail_of(conn, tid, "chenjie")
    assert dc["stage"] == "working" and dc["reject_pending"] is True and dc["allowed_actions"] == []


def test_transfer_preserves_rejection_in_history_only(conn):
    tid = build_task(conn, "dept_review")
    step(conn, tid, "liqiang", "reject", dt(2026, 11, 16, 10, 0), notify=False, note="缺少验收结论。")
    conn.execute("UPDATE users SET active = 0 WHERE userid = 'wangfang'")

    # 停用后转交重启办理。新经办人可查之前的材料，默认按本轮要求填报。
    step(conn, tid, "zhangwei", "transfer", dt(2026, 11, 16, 13, 0), notify=True, assignee_id="chenjie")
    row = workflow.get_task_row_or_404(conn, tid)
    assert row["assignee_id"] == "chenjie" and row["stage"] == "working"
    assigned = notes(conn, tid, "assigned")[-1]
    assert assigned["recipient_id"] == "chenjie"
    assert "经办人已调整为 陈杰" in assigned["content"]
    assert path_of(assigned["link"]) == f"/tasks/{tid}/fill?mode=progress"

    d = detail_of(conn, tid, "chenjie")
    assert not d["reject_pending"] and d["fill_mode"] == "progress"
    assert d["latest_reject"] is None and d["previous_reject"]
    assert any(e["note"]=="缺少验收结论。" for e in d["events"])
    assert d["my_action"]["action"] == "report" and d["my_action"]["label"] == "填报进度"
    home = workflow.home_data(conn, workflow.user_context(conn, "chenjie"), today=TODAY)
    assert all(r["id"] != tid for r in home["rejects"])

    # 停用账号无法再登录 / 调用接口
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "wangfang", action="report", version=row["version"], note="幽灵操作")
    assert err(ei) == (401, "UNAUTHENTICATED")

    # 新经办人补充材料后清除退回状态
    fid = upload_proof(conn, tid, "chenjie", "陈杰补充验收单.txt")
    step(conn, tid, "chenjie", "submit_close", dt(2026, 11, 17, 9, 0), notify=False,
         note="已补充验收结论。", file_ids=[fid])
    d = detail_of(conn, tid, "chenjie")
    assert d["stage"] == "dept_review" and d["reject_pending"] is False


# ---------------------------------------------------------------------------
# 5) 通知落地路径
# ---------------------------------------------------------------------------

def test_notification_paths_across_stages(conn):
    # 推进中（普通）
    tid = build_task(conn, "working")
    task = workflow.get_task_row_or_404(conn, tid)
    assert path_of(workflow.notification_link(conn, task, "wangfang", "assigned")) == f"/tasks/{tid}/fill?mode=progress"
    assert path_of(workflow.notification_link(conn, task, "wangfang", "progress_confirmed")) == f"/tasks/{tid}/fill?mode=progress"
    assert path_of(workflow.notification_link(conn, task, "wangfang", "remind_overdue")) == f"/tasks/{tid}/fill?mode=progress"
    assert path_of(workflow.notification_link(conn, task, "liqiang", "remind_overdue")) == f"/tasks/{tid}"
    assert path_of(workflow.notification_link(conn, task, "liqiang", "progress_todo")) == f"/tasks/{tid}/review"
    assert path_of(workflow.notification_link(conn, task, "zhangwei", "closed_notice")) == "/stats"
    assert path_of(workflow.notification_link(conn, task, "wangfang", "closed_notice")) == f"/tasks/{tid}"

    # 退回待补充（闭环模式）
    step(conn, tid, "wangfang", "report", dt(2026, 11, 13, 9, 0), note="填报")
    step(conn, tid, "liqiang", "confirm_progress", dt(2026, 11, 13, 10, 0))
    fid = upload_proof(conn, tid, "wangfang")
    step(conn, tid, "wangfang", "submit_close", dt(2026, 11, 13, 11, 0), note="完成", file_ids=[fid])
    step(conn, tid, "liqiang", "reject", dt(2026, 11, 13, 12, 0), note="补充附件")
    task = workflow.get_task_row_or_404(conn, tid)
    assert task["stage"] == "working"
    assert path_of(workflow.notification_link(conn, task, "wangfang", "rejected")) == f"/tasks/{tid}/fill?mode=close"
    assert path_of(workflow.notification_link(conn, task, "wangfang", "progress_confirmed")) == f"/tasks/{tid}/fill?mode=close"
    assert path_of(workflow.notification_link(conn, task, "wangfang", "assigned")) == f"/tasks/{tid}/fill?mode=close"
    assert path_of(workflow.notification_link(conn, task, "liqiang", "remind_regular")) == f"/tasks/{tid}"

    # 审核阶段：填写类通知回详情（避免填写页再跳转）
    tid2 = build_task(conn, "dept_review")
    task2 = workflow.get_task_row_or_404(conn, tid2)
    assert path_of(workflow.notification_link(conn, task2, "wangfang", "assigned")) == f"/tasks/{tid2}"
    assert path_of(workflow.notification_link(conn, task2, "wangfang", "remind_upcoming")) == f"/tasks/{tid2}"
    assert path_of(workflow.notification_link(conn, task2, "liqiang", "dept_review_todo")) == f"/tasks/{tid2}/review"
    assert path_of(workflow.notification_link(conn, task2, "liqiang", "remind_upcoming")) == f"/tasks/{tid2}/review"
    assert path_of(workflow.notification_link(conn, task2, "zhangwei", "remind_regular")) == f"/tasks/{tid2}"

    # 复核阶段：管理员提醒落复核页
    tid3 = build_task(conn, "final_review")
    task3 = workflow.get_task_row_or_404(conn, tid3)
    assert path_of(workflow.notification_link(conn, task3, "zhangwei", "remind_upcoming")) == f"/tasks/{tid3}/review"
    assert path_of(workflow.notification_link(conn, task3, "liqiang", "final_review_todo")) == f"/tasks/{tid3}"
    assert path_of(workflow.notification_link(conn, task3, "zhangwei", "final_review_todo")) == f"/tasks/{tid3}/review"
    assert path_of(workflow.notification_link(conn, task3, "wangfang", "remind_upcoming")) == f"/tasks/{tid3}"

    # 待指派：管理员提醒/待办回详情
    tid4 = build_task(conn, "pending_assign", helper_dept_ids=[])
    task4 = workflow.get_task_row_or_404(conn, tid4)
    assert path_of(workflow.notification_link(conn, task4, "liqiang", "assign_todo")) == f"/tasks/{tid4}"
    assert path_of(workflow.notification_link(conn, task4, "liqiang", "remind_upcoming")) == f"/tasks/{tid4}"


# ---------------------------------------------------------------------------
# 6) 作废：任意非终态可作废、终态不可作废、口径一致
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("stage", ["pending_assign", "working", "progress_review", "dept_review", "final_review"])
def test_cancel_from_every_open_stage(conn, stage):
    tid = build_task(conn, stage, notify=True)
    if stage == "final_review":
        # 复核阶段挂一条未发提醒，验证作废即停
        jobs.generate_reminders(conn, now=dt(2026, 11, 18, 10, 0))
        assert notes(conn, tid, "remind_upcoming")
    row = workflow.get_task_row_or_404(conn, tid)

    # 非管理员不可作废；作废原因必填
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid, "liqiang", "cancel", dt(2026, 11, 17, 9, 0), note="越权")
    assert err(ei) == (403, "FORBIDDEN")
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid, "zhangwei", "cancel", dt(2026, 11, 17, 9, 0), note="")
    assert err(ei) == (422, "VALIDATION_ERROR")

    pre_pending = {n["kind"] for n in notes(conn, tid) if n["status"] == "pending"}
    r = step(conn, tid, "zhangwei", "cancel", dt(2026, 11, 17, 9, 30), notify=True, note="工作调整，不再督办。")
    assert r["stage"] == "cancelled" and r["version"] == row["version"] + 1 and r["closed_at"] is None
    row2 = workflow.get_task_row_or_404(conn, tid)
    assert row2["stage"] == "cancelled" and row2["closed_at"] is None

    # 作废后任何可查看角色均无动作，展示为已作废且不标逾期；无关人员不可查看
    for uid in ROLES:
        user = workflow.user_context(conn, uid)
        if not workflow.can_view_task(conn, user, row2):
            with pytest.raises(workflow.AppError) as ei:
                detail_of(conn, tid, uid)
            assert err(ei) == (403, "FORBIDDEN")
            continue
        d = detail_of(conn, tid, uid)
        assert d["allowed_actions"] == []
        assert d["display_status"] == "cancelled" and d["display_status_label"] == "已作废"
        assert d["deadline_text"] == "已作废" and d["is_overdue"] is False
    # 终态上作废再试 → 409（管理员）/ 403（其他人）
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid, "zhangwei", "cancel", dt(2026, 11, 17, 10, 0), note="重复作废")
    assert err(ei) == (409, "STAGE_CONFLICT")

    # 通知：此前未发的通知全部作废，仅留作废说明
    ns = notes(conn, tid)
    pending = [n for n in ns if n["status"] == "pending"]
    assert pending and {n["kind"] for n in pending} == {"task_cancelled"}
    expected_recipients = {"liqiang"}
    if row2["assignee_id"]:
        expected_recipients.add(row2["assignee_id"])
    assert {n["recipient_id"] for n in pending} == expected_recipients
    cancelled_errors = {n["kind"]: n["last_error"] for n in ns if n["status"] == "cancelled"}
    assert pre_pending and all(cancelled_errors[k] == "task_cancelled" for k in pre_pending), (stage, cancelled_errors)
    disp = jobs.dispatch_pending(conn, now=dt(2026, 11, 17, 9, 35))
    assert disp["sent"] == len(expected_recipients)
    assert {n["kind"] for n in notes(conn, tid) if n["status"] == "sent"} == {"task_cancelled"}
    # 作废后不再生成提醒，也不计入扫描数
    later = jobs.generate_reminders(conn, now=dt(2026, 11, 25, 10, 0))
    assert later["planned"] == 0 and later["scanned"] == 0


def test_cancel_not_allowed_on_closed(conn):
    tid = build_task(conn, "closed")
    row = workflow.get_task_row_or_404(conn, tid)
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid, "zhangwei", "cancel", dt(2026, 11, 19, 9, 0), note="销号后作废")
    assert err(ei) == (409, "STAGE_CONFLICT")
    assert workflow.get_task_row_or_404(conn, tid)["stage"] == "closed"


# ---------------------------------------------------------------------------
# 7) 更正：字段、经办人、主办部门、审核人
# ---------------------------------------------------------------------------

def test_amend_fields_and_validation(conn):
    tid = build_task(conn, "pending_assign", helper_dept_ids=[12])
    r = step(conn, tid, "zhangwei", "amend", dt(2026, 11, 10, 10, 0), notify=True, note="按会议纪要调整",
             payload={
                 "title": "新标题", "description": "新描述", "source": "新来源",
                 "occurred_on": "2026-11-05", "due_on": "2026-11-25", "type_id": 3,
                 "helper_dept_ids": [13],
             })
    assert r["stage"] == "pending_assign" and r["version"] == 2 and r["closed_at"] is None
    row = workflow.get_task_row_or_404(conn, tid)
    assert (row["title"], row["description"], row["source"]) == ("新标题", "新描述", "新来源")
    assert (row["occurred_on"], row["due_on"], row["type_id"]) == ("2026-11-05", "2026-11-25", 3)
    assert workflow.get_helper_dept_ids(conn, tid) == [13]
    ev = workflow.list_events(conn, tid)[-1]
    assert ev["action"] == "amend" and "更正：" in ev["note"] and "按会议纪要调整" in ev["note"]
    assert "标题" in ev["note"] and "协办部门" in ev["note"]

    # 无改动 / 仅有说明 → 422
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid, "zhangwei", "amend", dt(2026, 11, 10, 10, 5), payload={"title": "新标题", "note": "只写说明"})
    assert err(ei) == (422, "VALIDATION_ERROR")
    # 字段校验
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid, "zhangwei", "amend", dt(2026, 11, 10, 10, 6), payload={"due_on": "2026-11-01"})
    assert err(ei) == (422, "VALIDATION_ERROR")
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid, "zhangwei", "amend", dt(2026, 11, 10, 10, 7), payload={"type_id": 999})
    assert err(ei) == (422, "VALIDATION_ERROR")
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid, "zhangwei", "amend", dt(2026, 11, 10, 10, 8), payload={"helper_dept_ids": [11]})
    assert err(ei) == (422, "VALIDATION_ERROR")
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid, "zhangwei", "amend", dt(2026, 11, 10, 10, 9), payload={"helper_dept_ids": "13"})
    assert err(ei) == (422, "VALIDATION_ERROR")
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid, "zhangwei", "amend", dt(2026, 11, 10, 10, 10), payload={"assignee_id": "wangfang"})
    assert err(ei) == (422, "VALIDATION_ERROR")
    assert "事项尚未指定经办人" in ei.value.message
    # 非管理员不可更正
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid, "liqiang", "amend", dt(2026, 11, 10, 10, 11), payload={"title": "越权"})
    assert err(ei) == (403, "FORBIDDEN")


def test_amend_owner_dept_resolves_or_requires_reviewer(conn):
    tid = build_task(conn, "pending_assign", helper_dept_ids=[12])
    # 改到投资发展部：自动解析为部门负责人陈明；原负责人李强不再可见 → 落地首页
    r = step(conn, tid, "zhangwei", "amend", dt(2026, 11, 10, 10, 0), notify=True,
             payload={"owner_dept_id": 17})
    assert r["version"] == 2
    row = workflow.get_task_row_or_404(conn, tid)
    assert row["owner_dept_id"] == 17 and row["reviewer_id"] == "chenming"
    ev = workflow.list_events(conn, tid)[-1]
    assert "主办部门" in ev["note"] and "审核人改为陈明" in ev["note"]
    amended = notes(conn, tid, "task_amended")
    assert {(n["recipient_id"], path_of(n["link"])) for n in amended} == {
        ("chenming", f"/tasks/{tid}"),
        ("liqiang", "/"),
    }
    assert "不再担任该事项审核人" in [n for n in amended if n["recipient_id"] == "liqiang"][0]["content"]

    # 新主办部门没有部门负责人时无法解析 → REVIEWER_UNRESOLVED
    tid2 = build_task(conn, "pending_assign")
    conn.execute("UPDATE memberships SET is_leader = 0 WHERE userid = 'chenming' AND dept_id = 17")
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid2, "zhangwei", "amend", dt(2026, 11, 10, 10, 0), payload={"owner_dept_id": 17})
    assert err(ei) == (422, "REVIEWER_UNRESOLVED")
    # 同时指定该部门在职成员为负责人/审核人则可完成
    r = step(conn, tid2, "zhangwei", "amend", dt(2026, 11, 10, 10, 5), notify=False,
             payload={"owner_dept_id": 17, "reviewer_id": "zhoutao"})
    assert r["version"] == 2
    row2 = workflow.get_task_row_or_404(conn, tid2)
    assert row2["owner_dept_id"] == 17 and row2["reviewer_id"] == "zhoutao"


def test_amend_assignee_and_owner_change_together(conn):
    tid = build_task(conn, "working", assignee="wangfang", notify=False)
    step(conn, tid, "zhangwei", "amend", dt(2026, 11, 12, 9, 0), notify=True, payload={"assignee_id": "chenjie"})
    row = workflow.get_task_row_or_404(conn, tid)
    assert row["assignee_id"] == "chenjie" and row["stage"] == "working"
    ev = workflow.list_events(conn, tid)[-1]
    assert "经办人由王芳改为陈杰" in ev["note"]
    amended = notes(conn, tid, "task_amended")
    paths = {(n["recipient_id"], path_of(n["link"])) for n in amended}
    assert paths == {
        ("liqiang", f"/tasks/{tid}"),
        ("chenjie", f"/tasks/{tid}/fill?mode=progress"),
        ("wangfang", "/"),
    }
    by_rcpt = {n["recipient_id"]: n for n in amended}
    assert "您已被调整为经办人" in by_rcpt["chenjie"]["content"]
    assert "您不再担任经办人" in by_rcpt["wangfang"]["content"]

    # 不合法经办人
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid, "zhangwei", "amend", dt(2026, 11, 12, 9, 5), payload={"assignee_id": "chenjie"})
    assert err(ei) == (422, "VALIDATION_ERROR")
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid, "zhangwei", "amend", dt(2026, 11, 12, 9, 6), payload={"assignee_id": "sunhao"})
    assert err(ei) == (422, "VALIDATION_ERROR")
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid, "zhangwei", "amend", dt(2026, 11, 12, 9, 7), payload={"assignee_id": 123})
    assert err(ei) == (422, "VALIDATION_ERROR")
    conn.execute("UPDATE users SET active = 0 WHERE userid = 'zhangqiang'")
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid, "zhangwei", "amend", dt(2026, 11, 12, 9, 8), payload={"assignee_id": "zhangqiang"})
    assert err(ei) == (422, "VALIDATION_ERROR")

    # 改主办部门但原经办人不属于新部门、未指定新经办人 → 422；同时指定则可完成
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid, "zhangwei", "amend", dt(2026, 11, 12, 9, 10), payload={"owner_dept_id": 12})
    assert err(ei) == (422, "VALIDATION_ERROR")
    assert "请同时指定新主办部门的经办人" in ei.value.message
    r = step(conn, tid, "zhangwei", "amend", dt(2026, 11, 12, 9, 15), notify=True,
             payload={"owner_dept_id": 12, "assignee_id": "sunhao"})
    assert r["version"] == workflow.get_task_row_or_404(conn, tid)["version"]
    row = workflow.get_task_row_or_404(conn, tid)
    assert (row["owner_dept_id"], row["assignee_id"], row["reviewer_id"]) == (12, "sunhao", "zhaomin")
    ev = workflow.list_events(conn, tid)[-1]
    assert "主办部门" in ev["note"] and "经办人由陈杰改为孙浩" in ev["note"] and "审核人改为赵敏" in ev["note"]
    amended = notes(conn, tid, "task_amended")
    latest_paths = {(n["recipient_id"], path_of(n["link"])) for n in amended[-4:]}
    assert ("sunhao", f"/tasks/{tid}/fill?mode=progress") in latest_paths
    assert ("zhaomin", f"/tasks/{tid}") in latest_paths
    assert ("chenjie", "/") in latest_paths
    assert ("liqiang", "/") in latest_paths


def test_amend_explicit_reviewer_and_terminal_guard(conn):
    tid = build_task(conn, "working")
    step(conn, tid, "zhangwei", "amend", dt(2026, 11, 12, 9, 0), notify=True, payload={"reviewer_id": "chenjie"})
    row = workflow.get_task_row_or_404(conn, tid)
    assert row["reviewer_id"] == "chenjie"
    by_rcpt = {n["recipient_id"]: n for n in notes(conn, tid, "task_amended")}
    assert path_of(by_rcpt["chenjie"]["link"]) == f"/tasks/{tid}"
    assert path_of(by_rcpt["liqiang"]["link"]) == f"/tasks/{tid}"
    assert path_of(by_rcpt["wangfang"]["link"]) == f"/tasks/{tid}/fill?mode=progress"

    closed = build_task(conn, "closed")
    with pytest.raises(workflow.AppError) as ei:
        step(conn, closed, "zhangwei", "amend", dt(2026, 11, 19, 9, 0), payload={"title": "销号后更正"})
    assert err(ei) == (409, "STAGE_CONFLICT")


# ---------------------------------------------------------------------------
# 8) 改派审核人与同步审核人
# ---------------------------------------------------------------------------

def test_reassign_reviewer_validation_and_candidates(conn):
    tid = build_task(conn, "working")
    conn.execute("UPDATE users SET active = 0 WHERE userid = 'zhangqiang'")
    for bad, code in ((None, "VALIDATION_ERROR"), (123, "VALIDATION_ERROR"), ("liqiang", "VALIDATION_ERROR"),
                      ("sunhao", "VALIDATION_ERROR"), ("zhangqiang", "VALIDATION_ERROR")):
        with pytest.raises(workflow.AppError) as ei:
            step(conn, tid, "zhangwei", "reassign_reviewer", dt(2026, 11, 12, 9, 0), reviewer_id=bad)
        assert err(ei) == (422, code), bad
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid, "liqiang", "reassign_reviewer", dt(2026, 11, 12, 9, 0), reviewer_id="chenjie")
    assert err(ei) == (403, "FORBIDDEN")

    step(conn, tid, "zhangwei", "reassign_reviewer", dt(2026, 11, 12, 9, 10), notify=True, reviewer_id="chenjie")
    row = workflow.get_task_row_or_404(conn, tid)
    assert row["reviewer_id"] == "chenjie" and row["stage"] == "working"
    ra = notes(conn, tid, "reviewer_reassigned")[-1]
    assert ra["recipient_id"] == "chenjie" and path_of(ra["link"]) == f"/tasks/{tid}"
    detail = detail_of(conn, tid, "zhangwei")
    cands = [m["userid"] for m in detail["reviewer_candidates"]]
    assert "chenjie" not in cands and "liqiang" in cands and "wangfang" not in cands  # 经办人不得自审
    assert "zhangqiang" not in cands  # 已停用

    # 投资发展部：指定审核人 + 部门成员均在候选内
    tid17 = build_task(conn, "pending_assign", owner_dept_id=17, helper_dept_ids=[])
    row17 = workflow.get_task_row_or_404(conn, tid17)
    assert row17["reviewer_id"] == "chenming"
    d17 = detail_of(conn, tid17, "zhangwei")
    assert [m["userid"] for m in d17["reviewer_candidates"]] == ["zhoutao"]
    # 该部门任务可改派给在职成员
    step(conn, tid17, "zhangwei", "reassign_reviewer", dt(2026, 11, 10, 11, 0), notify=False, reviewer_id="zhoutao")
    assert workflow.get_task_row_or_404(conn, tid17)["reviewer_id"] == "zhoutao"

    # 终态不可改派
    closed = build_task(conn, "closed")
    with pytest.raises(workflow.AppError) as ei:
        step(conn, closed, "zhangwei", "reassign_reviewer", dt(2026, 11, 19, 9, 0), reviewer_id="chenjie")
    assert err(ei) == (409, "STAGE_CONFLICT")


def test_sync_open_reviewers_skips_terminal_unchanged_and_unresolved(conn):
    t_work = build_task(conn, "working")
    t_final = build_task(conn, "final_review")
    t_closed = build_task(conn, "closed")
    t_cancel = build_cancelled(conn)
    t_ok = build_task(conn, "progress_review")
    # 已办结 / 已作废：直接改库模拟历史审核人，不应被同步
    conn.execute("UPDATE tasks SET reviewer_id = 'chenjie' WHERE id IN (?, ?)", (t_closed, t_cancel))
    for t in (t_work, t_final):
        step(conn, t, "zhangwei", "reassign_reviewer", dt(2026, 11, 17, 9, 0), notify=True, reviewer_id="chenjie")

    # 非管理员不可同步
    with pytest.raises(workflow.AppError) as ei:
        workflow.sync_open_reviewers(conn, "liqiang")
    assert err(ei) == (403, "FORBIDDEN")

    res = workflow.sync_open_reviewers(conn, "zhangwei", dept_id=11)
    assert {u["id"] for u in res["updated"]} == {t_work, t_final}
    assert all(u["reviewer_id"] == "liqiang" for u in res["updated"])
    assert res["skipped"] == []
    assert workflow.get_task_row_or_404(conn, t_ok)["reviewer_id"] == "liqiang"
    assert workflow.get_task_row_or_404(conn, t_closed)["reviewer_id"] == "chenjie"
    assert workflow.get_task_row_or_404(conn, t_cancel)["reviewer_id"] == "chenjie"
    # 改派通知只发给实际被改派的人
    assert {n["recipient_id"] for n in notes(conn, t_work, "reviewer_reassigned")} == {"chenjie", "liqiang"}

    # 某部门无法解析审核人：入 skipped，不改动该部门事项
    tid_un = build_task(conn, "pending_assign", owner_dept_id=14, helper_dept_ids=[])
    conn.execute("UPDATE memberships SET is_leader = 0 WHERE dept_id = 14")
    res = workflow.sync_open_reviewers(conn, "zhangwei", dept_id=14)
    assert res["updated"] == []
    assert res["skipped"] == [{"id": tid_un, "reason": "REVIEWER_UNRESOLVED"}]
    assert workflow.get_task_row_or_404(conn, tid_un)["reviewer_id"] == "xulei"


# ---------------------------------------------------------------------------
# 9) 转交（仅经办人已停用）
# ---------------------------------------------------------------------------

def test_transfer_only_when_assignee_inactive(conn):
    tid = build_task(conn, "working")
    row = workflow.get_task_row_or_404(conn, tid)
    admin = workflow.user_context(conn, "zhangwei")
    assert "transfer" not in workflow.allowed_actions(conn, admin, row)
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid, "zhangwei", "transfer", dt(2026, 11, 12, 9, 0), assignee_id="chenjie")
    assert err(ei) == (409, "STAGE_CONFLICT")

    conn.execute("UPDATE users SET active = 0 WHERE userid IN ('wangfang', 'zhangqiang')")
    row = workflow.get_task_row_or_404(conn, tid)
    assert "transfer" in workflow.allowed_actions(conn, admin, row)
    for bad, code in ((None, "VALIDATION_ERROR"), (123, "VALIDATION_ERROR"), ("sunhao", "VALIDATION_ERROR"),
                      ("zhangqiang", "VALIDATION_ERROR")):
        with pytest.raises(workflow.AppError) as ei:
            step(conn, tid, "zhangwei", "transfer", dt(2026, 11, 12, 9, 10), assignee_id=bad)
        assert err(ei) == (422, code), bad
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid, "liqiang", "transfer", dt(2026, 11, 12, 9, 10), assignee_id="chenjie")
    assert err(ei) == (403, "FORBIDDEN")

    step(conn, tid, "zhangwei", "transfer", dt(2026, 11, 12, 9, 20), notify=True, assignee_id="chenjie")
    row = workflow.get_task_row_or_404(conn, tid)
    assert row["assignee_id"] == "chenjie" and row["stage"] == "working"
    assert "transfer" not in workflow.allowed_actions(conn, admin, row)
    assigned = notes(conn, tid, "assigned")[-1]
    assert assigned["recipient_id"] == "chenjie" and path_of(assigned["link"]) == f"/tasks/{tid}/fill?mode=progress"
    assert "经办人已调整为 陈杰" in assigned["content"]
    ev = workflow.list_events(conn, tid)[-1]
    assert ev["action"] == "transfer" and "由 王芳 转交至 陈杰" in ev["note"]

    # 审核期间转交后必须重新提报，不沿用原审批。
    conn.execute("UPDATE users SET active = 1 WHERE userid = 'wangfang'")
    tid2 = build_task(conn, "dept_review")
    conn.execute("UPDATE users SET active = 0 WHERE userid = 'wangfang'")
    step(conn, tid2, "zhangwei", "transfer", dt(2026, 11, 17, 9, 0), notify=True, assignee_id="chenjie")
    row2 = workflow.get_task_row_or_404(conn, tid2)
    assert row2["stage"] == "working" and row2["assignee_id"] == "chenjie"
    assigned2 = notes(conn, tid2, "assigned")[-1]
    assert path_of(assigned2["link"]).startswith(f"/tasks/{tid2}/fill")
    d = detail_of(conn, tid2, "chenjie")
    assert d["stage"] == "working" and d["assignee_id"] == "chenjie"

    # 待指派（无经办人）不具备转交条件
    tid3 = build_task(conn, "pending_assign")
    with pytest.raises(workflow.AppError) as ei:
        step(conn, tid3, "zhangwei", "transfer", dt(2026, 11, 17, 9, 0), assignee_id="chenjie")
    assert err(ei) == (409, "STAGE_CONFLICT")


# ---------------------------------------------------------------------------
# 10) 统计 / 台账 / 首页口径与 overdue 清单
# ---------------------------------------------------------------------------

def test_stats_ledger_home_consistency(conn, client):
    d12 = dict(owner_dept_id=12, assignee="sunhao", reviewer="zhaomin", helper_dept_ids=[])
    a = build_task(conn, "working", due_on="2026-11-20")  # 已到期推进中（超期）
    b = build_cancelled(conn, due_on="2026-11-20")        # 已到期但作废，不计入统计
    c = build_task(conn, "closed", due_on="2026-11-20", **d12)   # 按时销号
    d = build_task(conn, "working", due_on="2026-12-05", **d12)  # 尚未到期
    e = build_task(conn, "final_review", due_on="2026-11-20", **d12)  # 已到期未销号
    assert all((a, b, c, d, e))

    stats = workflow.compute_stats(conn, as_of="2026-11-25")
    t = stats["totals"]
    assert t["tasks"] == 4 and t["expired"] == 3 and t["closed"] == 1 and t["on_time"] == 1
    assert t["overdue_closed"] == 0 and t["overdue_open"] == 2 and t["not_due"] == 1
    assert t["closed_all"] == 1 and t["in_progress"] == 3
    assert t["close_rate"] == 33.3 and t["on_time_rate"] == 33.3
    assert t["submitted_on_time"] == 2  # c 与 e 均在截止日前提交闭环
    assert t["submitted_on_time_rate"] == 66.7
    assert stats["status_counts"] == {"open": 1, "overdue_open": 2, "on_time_closed": 1, "late_closed": 0}
    assert stats["status_labels"]["cancelled"] == "已作废"
    by_dept = {row["dept_id"]: row for row in stats["by_dept"]}
    assert by_dept[11]["tasks"] == 1 and by_dept[11]["expired"] == 1 and by_dept[11]["closed"] == 0
    assert by_dept[11]["close_rate"] == 0.0 and by_dept[11]["close_rate_text"] == "0.0%"
    assert by_dept[12]["tasks"] == 3 and by_dept[12]["expired"] == 2 and by_dept[12]["closed"] == 1
    assert by_dept[12]["close_rate"] == 50.0

    # 台账口径
    def ids(bucket, as_of="2026-11-25"):
        res = workflow.list_tasks(conn, workflow.user_context(conn, "zhangwei"), bucket=bucket,
                                  as_of=as_of, today=TODAY, page_size=100)
        return [x["id"] for x in res["items"]]

    assert ids("overdue") == [a, e]
    assert sorted(ids("due")) == sorted([a, c, e])
    assert ids("closed") == [c]
    assert ids("on_time") == [c]
    assert ids("late_closed") == []
    assert sorted(ids("overdue_open")) == sorted([a, e])
    assert ids("open") == [d]
    assert ids("not_due") == [d]
    with pytest.raises(workflow.AppError) as ei:
        workflow.list_tasks(conn, workflow.user_context(conn, "zhangwei"), bucket="bogus")
    assert err(ei) == (422, "VALIDATION_ERROR")
    with pytest.raises(workflow.AppError) as ei:
        workflow.list_tasks(conn, workflow.user_context(conn, "zhangwei"), bucket="overdue", as_of="2026/11/25")
    assert err(ei) == (422, "VALIDATION_ERROR")

    # 首页：作废事项进入“已办结”并显示已作废
    wf_home = workflow.home_data(conn, workflow.user_context(conn, "wangfang"), today=TODAY)
    assert any(x["id"] == b and x["display_status"] == "cancelled" and x["deadline_text"] == "已作废"
               for x in wf_home["closed"])
    assert all(x["id"] != b for x in wf_home["todo"] + wf_home["related"])
    assert all(x["id"] != b for x in wf_home["upcoming"])
    assert all(x["id"] != b for x in wf_home["rejects"])

    # 页面与接口
    login(client, "zhangwei")
    r = client.get("/ledger", params={"bucket": "overdue", "as_of": "2026-11-25"})
    assert r.status_code == 200
    assert "当前超期未闭环事项（实时）" in r.text
    assert "闭环测试事项" in r.text
    r = client.get("/ledger", params={"stage": "cancelled"})
    assert r.status_code == 200 and "已作废" in r.text
    assert client.get("/stats", params={"as_of": "2026-11-25"}).status_code == 200
    r = client.get("/", params={"tab": "closed"})
    assert r.status_code == 200 and "已作废" in r.text
    r = client.get(f"/tasks/{b}")
    assert r.status_code == 200 and "已作废" in r.text
    r = client.get("/api/v1/tasks", params={"bucket": "overdue", "as_of": "2026-11-25", "page_size": 100})
    assert r.status_code == 200
    assert {x["id"] for x in r.json()["items"]} == {a, e}
    r = client.get("/api/v1/tasks", params={"bucket": "bogus"})
    assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"
    r = client.get("/api/v1/tasks", params={"bucket": "overdue", "as_of": "bad-date"})
    assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"
    logout(client)
    login(client, "wangfang")
    assert client.get("/", params={"tab": "todo"}).status_code == 200
    assert client.get(f"/tasks/{b}").status_code == 200
    logout(client)


# ---------------------------------------------------------------------------
# 11) 页面与 API 冒烟：全阶段 × 全角色
# ---------------------------------------------------------------------------

def test_pages_smoke_all_stages_and_roles(conn, client):
    tasks = {stage: build_task(conn, stage) for stage in
             ("pending_assign", "working", "progress_review", "dept_review", "final_review", "closed", "cancelled")}
    for uid in ROLES:
        user = workflow.user_context(conn, uid)
        login(client, uid)
        assert client.get("/").status_code == 200
        assert client.get("/ledger").status_code == (200 if (user["is_admin"] or user["is_exec"] or user["managed_dept_ids"]) else 403)
        assert client.get("/stats").status_code == (200 if (user["is_admin"] or user["is_exec"] or user["managed_dept_ids"]) else 403)
        assert client.get("/admin/config").status_code == (200 if user["is_admin"] else 403)
        assert client.get("/api/v1/me").status_code == 200
        for stage, tid in tasks.items():
            row = workflow.get_task_row_or_404(conn, tid)
            visible = workflow.can_view_task(conn, user, row)
            r = client.get(f"/tasks/{tid}")
            assert r.status_code == (200 if visible else 403), (uid, stage, r.status_code)
            # 填写页
            r = client.get(f"/tasks/{tid}/fill", follow_redirects=False)
            if not visible:
                assert r.status_code == 403, (uid, stage)
            elif stage == "working" and row["assignee_id"] == uid:
                assert r.status_code == 200, (uid, stage)
                assert "申请闭环" not in r.text or "日常填报" in r.text
            elif stage == "working":
                assert r.status_code == 403, (uid, stage)
            else:
                assert r.status_code == 302, (uid, stage)
            # 审核页
            r = client.get(f"/tasks/{tid}/review", follow_redirects=False)
            if stage in ("progress_review", "dept_review", "final_review"):
                expected_action = {"progress_review": "confirm_progress", "dept_review": "approve_dept",
                                   "final_review": "approve_final"}[stage]
                ok = expected_action in workflow.allowed_actions(conn, user, row)
                assert r.status_code == (200 if ok else 403), (uid, stage, r.status_code)
            else:
                assert r.status_code == 302, (uid, stage)
            assert client.get(f"/api/v1/tasks/{tid}").status_code == (200 if visible else 403), (uid, stage)
        logout(client)


def test_detail_amend_form_and_config_transfer_list_render(conn, client):
    tid = build_task(conn, "working")
    conn.execute("UPDATE users SET active = 0 WHERE userid = 'liqiang'")
    conn.execute("UPDATE users SET active = 0 WHERE userid = 'wangfang'")
    login(client, "zhangwei")
    r = client.get(f"/tasks/{tid}")
    assert r.status_code == 200
    assert 'id="amendAssignee"' in r.text and 'data-dept="11"' in r.text
    assert 'id="transferSelect"' in r.text
    assert 'id="reassignSelect"' not in r.text and "改派审核人" not in r.text
    # 转交清单：经办人与审核人均停用；候选里出现工程管理部其他在职成员
    r = client.get("/admin/config", params={"tab": "roles"})
    assert r.status_code == 200
    assert "经办人已停用" in r.text and "部门负责人已停用" in r.text
    assert f'data-transfer-select="{tid}"' in r.text and f'data-reassign-select="{tid}"' in r.text
    assert "陈杰" in r.text
    logout(client)


def test_fill_page_defaults_to_reject_mode(conn, client):
    tid = build_task(conn, "dept_review")
    step(conn, tid, "liqiang", "reject", dt(2026, 11, 16, 10, 0), notify=False, note="补充验收单")
    login(client, "wangfang")
    r = client.get(f"/tasks/{tid}/fill")
    assert r.status_code == 200 and "申请闭环" in r.text and "完成说明" in r.text
    r = client.get(f"/tasks/{tid}/fill", params={"mode": "progress"})
    assert r.status_code == 200 and "填报进度" in r.text and "进度说明" in r.text
    # 首页“补充材料”直达闭环补充页
    r = client.get("/", params={"tab": "todo"})
    assert r.status_code == 200 and f"/tasks/{tid}/fill?mode=close" in r.text and "退回原因：补充验收单" in r.text
    logout(client)


# ---------------------------------------------------------------------------
# 12) API 端到端闭环与权限
# ---------------------------------------------------------------------------

def test_api_end_to_end_and_permissions(client, conn):
    t = make_task(conn, notify=True)
    tid = t["id"]

    # 未登录 401
    r = client.get("/api/v1/tasks")
    assert r.status_code == 401 and r.json()["code"] == "UNAUTHENTICATED"

    login(client, "liqiang")
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={"action": "assign", "version": 1, "assignee_id": "wangfang"})
    assert r.status_code == 200 and r.json()["stage"] == "working" and r.json()["version"] == 2
    logout(client)

    login(client, "wangfang")
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={"action": "report", "version": 2, "note": "已推进。"})
    assert r.status_code == 200 and r.json()["stage"] == "progress_review" and r.json()["version"] == 3
    # 越权 / 非法动作 / 阶段不符（待审阶段经办人不能再填报）
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={"action": "approve_final", "version": 3})
    assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN"
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={"action": "fly", "version": 3})
    assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={"action": "report", "version": 3, "note": "x"})
    assert r.status_code == 409 and r.json()["code"] == "STAGE_CONFLICT"
    r = client.post("/api/v1/jobs/reminders")
    assert r.status_code == 403
    assert client.get("/api/v1/notifications").status_code == 403
    logout(client)

    login(client, "liqiang")
    # 阶段与角色符合但版本过期 → VERSION_CONFLICT
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={"action": "confirm_progress", "version": 2, "note": "继续"})
    assert r.status_code == 409 and r.json()["code"] == "VERSION_CONFLICT"
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={"action": "confirm_progress", "version": 3, "note": "继续"})
    assert r.status_code == 200 and r.json()["stage"] == "working" and r.json()["version"] == 4
    logout(client)

    login(client, "wangfang")
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={
        "action": "submit_close", "version": 4, "note": "完成", "file_ids": []})
    assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"
    r = client.post("/api/v1/files", data={"purpose": "proof", "task_id": str(tid)},
                    files={"file": ("验收单.txt", "验收通过".encode("utf-8"), "text/plain")})
    assert r.status_code == 201, r.text
    fid = r.json()["file_id"]
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={
        "action": "submit_close", "version": 4, "note": "完成", "file_ids": [fid]})
    assert r.status_code == 200 and r.json()["stage"] == "dept_review" and r.json()["version"] == 5
    logout(client)

    login(client, "liqiang")
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={"action": "approve_dept", "version": 5, "note": "同意"})
    assert r.status_code == 200 and r.json()["stage"] == "final_review" and r.json()["version"] == 6
    logout(client)

    login(client, "zhangwei")
    # 复核期间拒绝替换事项与经办人，纯改期仍可操作
    r = client.patch(f"/api/v1/tasks/{tid}", json={
        "version": 6, "title": "复核前更正标题", "assignee_id": "chenjie", "note": "调整经办人"})
    assert r.status_code == 409 and r.json()["code"] == "STAGE_CONFLICT"
    assert workflow.get_task_row_or_404(conn,tid)["assignee_id"] == "wangfang"
    r = client.patch(f"/api/v1/tasks/{tid}",json={"version":6,"due_on":"2027-03-20","note":"补充验收周期"})
    assert r.status_code == 200 and r.json()["stage"] == "final_review" and r.json()["version"] == 7
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={"action": "approve_final", "version": 7, "note": "销号"})
    assert r.status_code == 200 and r.json()["stage"] == "closed" and r.json()["closed_at"]
    # 终态后任何动作被拒
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={"action": "approve_final", "version": 8})
    assert r.status_code == 409 and r.json()["code"] == "STAGE_CONFLICT"
    r = client.patch(f"/api/v1/tasks/{tid}", json={"version": 8, "title": "销号后更正"})
    assert r.status_code == 409 and r.json()["code"] == "STAGE_CONFLICT"
    r = client.post(f"/api/v1/tasks/{tid}/actions", json={"action": "cancel", "version": 8, "note": "销号后作废"})
    assert r.status_code == 409 and r.json()["code"] == "STAGE_CONFLICT"
    # 管理接口
    assert client.post("/api/v1/jobs/sync-reviewers", json={"dept_id": 11}).status_code == 200
    r = client.post("/api/v1/jobs/reminders")
    assert r.status_code == 200 and {"planned", "scanned", "sent", "cancelled"} <= set(r.json())
    assert client.get("/api/v1/notifications").status_code == 200
    assert client.get("/api/v1/tasks/99999").status_code == 404
    logout(client)

    # 停用账号的已有会话立即失效
    login(client, "wangfang")
    assert client.get("/api/v1/me").status_code == 200
    conn.execute("UPDATE users SET active = 0 WHERE userid = 'wangfang'")
    assert client.get("/api/v1/me").status_code == 401
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 302 and "/auth/wecom/login" in r.headers["location"]
    logout(client)


@pytest.mark.parametrize("stage", ["progress_review", "dept_review", "final_review"])
def test_review_requires_return_before_owner_change(conn, stage):
    tid = build_task(conn, stage)
    payload = {"owner_dept_id": 12, "assignee_id": "sunhao"}
    with pytest.raises(workflow.AppError) as exc:
        step(conn, tid, "zhangwei", "amend", dt(2026, 11, 19, 9, 0), payload=payload)
    assert exc.value.status_code == 409
    reviewer = "zhangwei" if stage == "final_review" else "liqiang"
    step(conn, tid, reviewer, "reject", dt(2026, 11, 19, 10, 0), note="更正后再提交")
    step(conn, tid, "zhangwei", "amend", dt(2026, 11, 19, 11, 0), payload=payload)
    assert workflow.get_task_row_or_404(conn, tid)["reviewer_id"] == "zhaomin"


def test_changed_assignment_and_due_cancel_stale_messages(conn):
    tid = build_task(conn, "working", notify=True)
    jobs.generate_reminders(conn, now=dt(2026, 11, 19, 10, 0))
    assert notes(conn, tid, "remind_upcoming")
    step(conn, tid, "zhangwei", "amend", dt(2026, 11, 19, 11, 0),
         note="变更经办人，调整验收时间", payload={"due_on": "2026-12-10", "assignee_id": "chenjie"})
    assert notes(conn, tid, "assigned")[0]["status"] == "cancelled"
    assert all(n["status"] == "cancelled" for n in notes(conn, tid, "remind_upcoming"))
