"""业务流程测试：建单 → 指派 → 填报 → 确认 → 申请闭环 → 部门审核 → 复核销号 → 退回再提交 → 转交。"""

from __future__ import annotations

import pytest

from conftest import dt, err
from app import workflow


def make_task(conn, **overrides) -> dict:
    data = {
        "title": "完成 11 月结算单核对并出具说明",
        "description": "核对 11 月结算数据，差异逐项说明。",
        "source": "2026 年 11 月月度经营分析会纪要",
        "occurred_on": "2026-11-10",
        "due_on": "2026-11-20",
        "type_id": 2,  # 月度
        "owner_dept_id": 11,  # 工程管理部（负责人李强）
        "helper_dept_ids": [12],
    }
    data.update(overrides)
    return workflow.create_task(conn, "zhangwei", data, now=dt(2026, 11, 10, 9, 10))


def upload_proof(conn, task_id: int, uploader: str, name: str = "验收单.txt") -> int:
    res = workflow.create_file(conn, uploader, name, "验收记录".encode("utf-8"), "proof", task_id=task_id)
    return res["file_id"]


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def test_full_lifecycle_from_create_to_closed(conn):
    t = make_task(conn)
    tid = t["id"]
    assert t["stage"] == "pending_assign"
    assert t["reviewer_id"] == "liqiang"  # 工程管理部唯一在职负责人
    assert t["version"] == 1
    assert t["code"].startswith("DB-2026-")

    # 1) 负责人指定经办人
    r = workflow.apply_action(conn, tid, "liqiang", action="assign", version=1,
                              assignee_id="wangfang", now=dt(2026, 11, 11, 9, 40))
    assert (r["stage"], r["version"]) == ("working", 2)

    # 2) 经办人填报进度
    r = workflow.apply_action(conn, tid, "wangfang", action="report", version=2,
                              note="已完成数据核对，正在整理差异说明。", now=dt(2026, 11, 13, 14, 30))
    assert (r["stage"], r["version"]) == ("progress_review", 3)

    # 3) 负责人确认进度 → 回到推进中
    r = workflow.apply_action(conn, tid, "liqiang", action="confirm_progress", version=3,
                              note="请补充差异原因。", now=dt(2026, 11, 14, 16, 10))
    assert (r["stage"], r["version"]) == ("working", 4)

    # 4) 经办人申请闭环：必须至少一份本人上传、属于本事项、未被使用的证明附件
    fid = upload_proof(conn, tid, "wangfang")
    r = workflow.apply_action(conn, tid, "wangfang", action="submit_close", version=4,
                              note="差异已逐项说明，申请闭环。", file_ids=[fid], now=dt(2026, 11, 15, 10, 0))
    assert (r["stage"], r["version"]) == ("dept_review", 5)

    # 5) 部门负责人审核通过 → 交战略经营部复核
    r = workflow.apply_action(conn, tid, "liqiang", action="approve_dept", version=5,
                              note="同意，提交复核。", now=dt(2026, 11, 16, 12, 0))
    assert (r["stage"], r["version"]) == ("final_review", 6)

    # 6) 战略经营部复核通过 → 正式销号
    r = workflow.apply_action(conn, tid, "zhangwei", action="approve_final", version=6,
                              note="复核无误，销号。", now=dt(2026, 11, 18, 17, 0))
    assert r["stage"] == "closed" and r["version"] == 7
    assert r["closed_at"] == "2026-11-18T17:00:00+08:00"

    # 事件流水完整、可追溯
    events = workflow.list_events(conn, tid)
    actions = [e["action"] for e in events]
    assert actions == ["create", "assign", "report", "confirm_progress", "submit_close",
                       "approve_dept", "approve_final"]
    close_event = [e for e in events if e["action"] == "submit_close"][0]
    assert [f["file_id"] for f in close_event["files"]] == [fid]

    # 销号后详情：展示状态为按时关闭，任何角色都不再有可执行动作
    detail = workflow.get_task_detail(conn, workflow.user_context(conn, "wangfang"), tid,
                                      today=dt(2026, 11, 25).date())
    assert detail["stage"] == "closed"
    assert detail["display_status"] == "on_time_closed"
    assert detail["allowed_actions"] == []
    assert detail["reviewer_name"] == "李强"
    assert detail["assignee_name"] == "王芳"

    # 销号后不能再执行任何动作
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "zhangwei", action="approve_final", version=7)
    assert err(ei) == (409, "STAGE_CONFLICT")


def test_late_close_is_marked_late(conn):
    t = make_task(conn)
    tid = t["id"]
    v = 1
    v = workflow.apply_action(conn, tid, "liqiang", action="assign", version=v, assignee_id="wangfang")["version"]
    v = workflow.apply_action(conn, tid, "wangfang", action="report", version=v, note="推进中")["version"]
    v = workflow.apply_action(conn, tid, "liqiang", action="confirm_progress", version=v)["version"]
    fid = upload_proof(conn, tid, "wangfang")
    v = workflow.apply_action(conn, tid, "wangfang", action="submit_close", version=v, note="完成",
                              file_ids=[fid])["version"]
    v = workflow.apply_action(conn, tid, "liqiang", action="approve_dept", version=v)["version"]
    workflow.apply_action(conn, tid, "zhangwei", action="approve_final", version=v,
                          now=dt(2026, 11, 25, 10, 0))
    detail = workflow.get_task_detail(conn, workflow.user_context(conn, "liqiang"), tid,
                                      today=dt(2026, 11, 26).date())
    assert detail["display_status"] == "late_closed"
    assert detail["deadline_class"] == "closed-late"


# ---------------------------------------------------------------------------
# 建单校验
# ---------------------------------------------------------------------------

def test_create_task_permission_and_validation(conn):
    # 非管理员不能建单
    with pytest.raises(workflow.AppError) as ei:
        workflow.create_task(conn, "liqiang", {
            "title": "x", "source": "x", "occurred_on": "2026-11-10", "due_on": "2026-11-20",
            "type_id": 2, "owner_dept_id": 11,
        })
    assert err(ei) == (403, "FORBIDDEN")

    base = {
        "title": "测试事项", "description": "", "source": "周例会纪要",
        "occurred_on": "2026-11-10", "due_on": "2026-11-20",
        "type_id": 2, "owner_dept_id": 11, "helper_dept_ids": [],
    }

    # 截止日期早于产生时间
    with pytest.raises(workflow.AppError) as ei:
        make_task(conn, **{**base, "title": "x", "due_on": "2026-11-01"})
    assert err(ei) == (422, "VALIDATION_ERROR")

    # 协办部门不能与主办相同
    with pytest.raises(workflow.AppError) as ei:
        make_task(conn, **{**base, "title": "x", "helper_dept_ids": [11]})
    assert err(ei) == (422, "VALIDATION_ERROR")

    # 主办部门不能是公司根节点
    with pytest.raises(workflow.AppError) as ei:
        make_task(conn, **{**base, "title": "x", "owner_dept_id": 1})
    assert err(ei) == (422, "VALIDATION_ERROR")

    # 类型必须存在且启用
    with pytest.raises(workflow.AppError) as ei:
        make_task(conn, **{**base, "title": "x", "type_id": 999})
    assert err(ei) == (422, "VALIDATION_ERROR")

    # 必填字段缺失
    with pytest.raises(workflow.AppError) as ei:
        make_task(conn, **{**base, "title": "   "})
    assert err(ei) == (422, "VALIDATION_ERROR")

    # 来源纪要文件必须存在且为 minutes 用途
    minutes_file = workflow.create_file(conn, "zhangwei", "纪要.txt", b"content", "minutes", now=dt(2026, 11, 1))
    res = make_task(conn, **{**base, "title": "带纪要来源的事项", "source_file_id": minutes_file["file_id"]})
    assert res["stage"] == "pending_assign"

    with pytest.raises(workflow.AppError) as ei:
        make_task(conn, **{**base, "title": "来源文件不存在", "source_file_id": 99999})
    assert err(ei) == (422, "VALIDATION_ERROR")

    # 编号在同一天内递增且不重复
    res2 = make_task(conn, **{**base, "title": "同日第二个事项"})
    assert res2["code"] != res["code"]
    assert res2["code"] > res["code"]


def test_reviewer_resolution_requires_single_or_designated(conn):
    # 工程管理部新增第二位负责人 → 负责人不唯一
    conn.execute("UPDATE memberships SET is_leader = 1 WHERE userid = 'chenjie' AND dept_id = 11")
    with pytest.raises(workflow.AppError) as ei:
        make_task(conn)
    assert err(ei) == (422, "REVIEWER_UNRESOLVED")

    # 指定审核人后即可正常派发
    workflow.set_user_roles(conn, "zhangwei", "chenming", {"roles": [{"role": "reviewer", "scope_dept_id": 11}]})
    resolved = workflow.resolve_reviewer(conn, 11)
    assert resolved == {"userid": "chenming", "name": "陈明", "source": "designated"}
    res = make_task(conn)
    assert res["reviewer_id"] == "chenming"

    # 非管理员不能授权角色
    with pytest.raises(workflow.AppError) as ei:
        workflow.set_user_roles(conn, "liqiang", "wangfang", {"roles": [{"role": "admin"}]})
    assert err(ei) == (403, "FORBIDDEN")

    # 不能移除最后一名管理员
    with pytest.raises(workflow.AppError) as ei:
        workflow.set_user_roles(conn, "zhangwei", "zhangwei", {"roles": []})
    assert err(ei) == (422, "VALIDATION_ERROR")


# ---------------------------------------------------------------------------
# 阶段冲突 / 版本冲突 / 角色不符
# ---------------------------------------------------------------------------

def test_stage_conflict_version_conflict_and_role_checks(conn):
    t = make_task(conn)
    tid = t["id"]

    # 待指派阶段不能填报
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "wangfang", action="report", version=1, note="x")
    assert err(ei) == (403, "FORBIDDEN")  # 王芳不是审核人，先被判角色不符

    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "liqiang", action="report", version=1, note="x")
    assert err(ei) == (403, "FORBIDDEN")

    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "liqiang", action="approve_dept", version=1)
    assert err(ei) == (409, "STAGE_CONFLICT")

    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "zhangwei", action="approve_final", version=1)
    assert err(ei) == (409, "STAGE_CONFLICT")

    # 指派：经办人必须是主办部门在职成员
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "liqiang", action="assign", version=1, assignee_id="sunhao")
    assert err(ei) == (422, "VALIDATION_ERROR")  # 孙浩在电力营销部

    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "liqiang", action="assign", version=1, assignee_id="nobody")
    assert err(ei) == (422, "VALIDATION_ERROR")

    # 非审核人且非管理员不能指派
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "wangfang", action="assign", version=1, assignee_id="chenjie")
    assert err(ei) == (403, "FORBIDDEN")

    r = workflow.apply_action(conn, tid, "liqiang", action="assign", version=1, assignee_id="wangfang")
    assert r["version"] == 2

    # 旧版本号提交 → 409 VERSION_CONFLICT
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "wangfang", action="report", version=1, note="用旧版本提交")
    assert err(ei) == (409, "VERSION_CONFLICT")

    # version 必须为整数
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "wangfang", action="report", version="2", note="x")
    assert err(ei) == (422, "VALIDATION_ERROR")

    # 非经办人不能填报
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "liqiang", action="report", version=2, note="x")
    assert err(ei) == (403, "FORBIDDEN")

    # 进度说明必填
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "wangfang", action="report", version=2, note="   ")
    assert err(ei) == (422, "VALIDATION_ERROR")

    # 未知动作
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "wangfang", action="fly", version=2)
    assert err(ei) == (422, "VALIDATION_ERROR")

    # 不存在的事项
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, 99999, "wangfang", action="report", version=2, note="x")
    assert err(ei) == (404, "TASK_NOT_FOUND")


# ---------------------------------------------------------------------------
# 退回再提交
# ---------------------------------------------------------------------------

def _to_working_with_report(conn, **over):
    t = make_task(conn, **over)
    tid = t["id"]
    workflow.apply_action(conn, tid, "liqiang", action="assign", version=1, assignee_id="wangfang")
    workflow.apply_action(conn, tid, "wangfang", action="report", version=2, note="已核对 11 月结算数据。")
    return tid


def test_reject_in_progress_review_requires_note(conn):
    tid = _to_working_with_report(conn)
    assert workflow.get_task_row_or_404(conn, tid)["version"] == 3

    # 退回必须填写原因
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "liqiang", action="reject", version=3, note="")
    assert err(ei) == (422, "VALIDATION_ERROR")

    # 非当前审核人不能退回
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "zhangwei", action="reject", version=3, note="管理员也不能代审")
    assert err(ei) == (403, "FORBIDDEN")

    r = workflow.apply_action(conn, tid, "liqiang", action="reject", version=3, note="差异原因未说明，请补充。")
    assert (r["stage"], r["version"]) == ("working", 4)

    # 退回后：经办人待办里出现退回原因与“补充材料”动作
    wf = workflow.user_context(conn, "wangfang")
    today = dt(2026, 11, 13).date()
    home = workflow.home_data(conn, wf, today=today)
    assert home["counts"]["todo"] == 1
    assert home["todo"][0]["latest_reject_note"] == "差异原因未说明，请补充。"
    assert home["todo"][0]["my_action"]["label"] == "补充材料"
    assert home["todo"][0]["my_action"]["href"] == f"/tasks/{tid}/fill?mode=progress"
    assert home["rejects"][0]["note"] == "差异原因未说明，请补充。"
    detail = workflow.get_task_detail(conn, wf, tid, today=today)
    assert detail["latest_reject"]["note"] == "差异原因未说明，请补充。"
    assert detail["latest_reject"]["actor_name"] == "李强"

    # 经办人补充后重新提交 → 最新事件变为 report，退回提示消失
    r = workflow.apply_action(conn, tid, "wangfang", action="report", version=4, note="已补充差异原因。")
    assert (r["stage"], r["version"]) == ("progress_review", 5)
    detail2 = workflow.get_task_detail(conn, wf, tid, today=today)
    assert detail2["latest_reject"] is None
    assert detail2["latest_note"]["note"] == "已补充差异原因。"


def test_reject_in_dept_review_and_final_review(conn):
    tid = _to_working_with_report(conn)
    v = workflow.apply_action(conn, tid, "liqiang", action="confirm_progress", version=3)["version"]
    fid1 = upload_proof(conn, tid, "wangfang", "验收单-1.txt")
    v = workflow.apply_action(conn, tid, "wangfang", action="submit_close", version=v, note="申请闭环",
                              file_ids=[fid1])["version"]
    assert workflow.get_task_row_or_404(conn, tid)["stage"] == "dept_review"

    # 部门审核退回 → 回到推进中
    v = workflow.apply_action(conn, tid, "liqiang", action="reject", version=v, note="缺少财务会签意见")
    v = v["version"]
    row = workflow.get_task_row_or_404(conn, tid)
    assert row["stage"] == "working"
    home_close = workflow.home_data(conn, workflow.user_context(conn, "wangfang"))
    close_item = next(d for d in home_close["todo"] if d["id"] == tid)
    assert close_item["my_action"]["label"] == "补充材料"
    assert close_item["my_action"]["href"] == f"/tasks/{tid}/fill?mode=close"

    # 已用于上次提交的证明附件不能重复使用
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "wangfang", action="submit_close", version=v, note="重提",
                              file_ids=[fid1])
    assert err(ei) == (422, "INVALID_ATTACHMENT")

    # 重新上传新的证明附件后可再次提交
    fid2 = upload_proof(conn, tid, "wangfang", "财务会签单.txt")
    v = workflow.apply_action(conn, tid, "wangfang", action="submit_close", version=v, note="已补充财务会签",
                              file_ids=[fid2])["version"]
    v = workflow.apply_action(conn, tid, "liqiang", action="approve_dept", version=v, note="同意")["version"]
    assert workflow.get_task_row_or_404(conn, tid)["stage"] == "final_review"

    # 复核环节退回：仅战略经营部可操作
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "liqiang", action="reject", version=v, note="越权退回")
    assert err(ei) == (403, "FORBIDDEN")
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "liqiang", action="approve_final", version=v)
    assert err(ei) == (403, "FORBIDDEN")

    v = workflow.apply_action(conn, tid, "zhangwei", action="reject", version=v,
                              note="请补充闭环后评估，暂不销号")["version"]
    row = workflow.get_task_row_or_404(conn, tid)
    assert row["stage"] == "working" and row["closed_at"] is None

    # 退回后经办人重新提交 → 重新走两级审核直至销号
    fid3 = upload_proof(conn, tid, "wangfang", "闭环后评估.txt")
    v = workflow.apply_action(conn, tid, "wangfang", action="submit_close", version=v, note="已补充后评估",
                              file_ids=[fid3])["version"]
    v = workflow.apply_action(conn, tid, "liqiang", action="approve_dept", version=v)["version"]
    r = workflow.apply_action(conn, tid, "zhangwei", action="approve_final", version=v)
    assert r["stage"] == "closed"

    actions = [e["action"] for e in workflow.list_events(conn, tid)]
    assert actions.count("reject") == 2 and actions.count("submit_close") == 3


# ---------------------------------------------------------------------------
# 证明附件归属校验
# ---------------------------------------------------------------------------

def test_submit_close_attachment_ownership_rules(conn):
    t1 = _task_working(conn, title="事项一")
    t2 = _task_working(conn, title="事项二")
    fid_t1 = upload_proof(conn, t1, "wangfang", "事项一证明.txt")
    fid_t2 = upload_proof(conn, t2, "wangfang", "事项二证明.txt")
    v = workflow.get_task_row_or_404(conn, t1)["version"]

    # 未上传附件
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, t1, "wangfang", action="submit_close", version=v, note="完成", file_ids=[])
    assert err(ei) == (422, "VALIDATION_ERROR")

    # 附件不属于本事项
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, t1, "wangfang", action="submit_close", version=v, note="完成", file_ids=[fid_t2])
    assert err(ei) == (422, "INVALID_ATTACHMENT")

    # 附件不是证明用途（纪要）
    minutes = workflow.create_file(conn, "zhangwei", "周例会纪要.txt", b"meeting", "minutes")
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, t1, "wangfang", action="submit_close", version=v, note="完成",
                              file_ids=[minutes["file_id"]])
    assert err(ei) == (422, "INVALID_ATTACHMENT")

    # 不存在的附件
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, t1, "wangfang", action="submit_close", version=v, note="完成", file_ids=[99999])
    assert err(ei) == (422, "INVALID_ATTACHMENT")

    # 非经办人（即使是审核人）不能为该事项上传证明附件
    with pytest.raises(workflow.AppError) as ei:
        workflow.create_file(conn, "liqiang", "负责人上传.txt", b"x", "proof", task_id=t1)
    assert err(ei) == (403, "FORBIDDEN")

    # 正常提交
    r = workflow.apply_action(conn, t1, "wangfang", action="submit_close", version=v, note="完成",
                              file_ids=[fid_t1])
    assert r["stage"] == "dept_review"


def _task_working(conn, title: str = "推进事项") -> int:
    t = make_task(conn, title=title)
    tid = t["id"]
    workflow.apply_action(conn, tid, "liqiang", action="assign", version=1, assignee_id="wangfang")
    return tid


# ---------------------------------------------------------------------------
# 人员停用后的转交
# ---------------------------------------------------------------------------

def test_transfer_only_when_assignee_inactive(conn):
    tid = _task_working(conn)
    v = workflow.get_task_row_or_404(conn, tid)["version"]

    # 经办人在职时不允许转交
    zhang = workflow.user_context(conn, "zhangwei")
    assert "transfer" not in workflow.allowed_actions(conn, zhang, workflow.get_task_row_or_404(conn, tid))
    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "zhangwei", action="transfer", version=v, assignee_id="chenjie")
    assert err(ei) == (409, "STAGE_CONFLICT")

    # 经办人停用后：仅管理员可转交，且接收人须为主办部门在职成员
    conn.execute("UPDATE users SET active = 0 WHERE userid = 'wangfang'")
    row = workflow.get_task_row_or_404(conn, tid)
    assert "transfer" in workflow.allowed_actions(conn, zhang, row)
    assert workflow.user_context(conn, "wangfang") is None

    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "liqiang", action="transfer", version=v, assignee_id="chenjie")
    assert err(ei) == (403, "FORBIDDEN")

    with pytest.raises(workflow.AppError) as ei:
        workflow.apply_action(conn, tid, "zhangwei", action="transfer", version=v, assignee_id="sunhao")
    assert err(ei) == (422, "VALIDATION_ERROR")

    r = workflow.apply_action(conn, tid, "zhangwei", action="transfer", version=v, assignee_id="chenjie")
    row = workflow.get_task_row_or_404(conn, tid)
    assert row["assignee_id"] == "chenjie" and row["stage"] == "working"
    assert r["version"] == v + 1

    # 转交后由新经办人继续办理
    r = workflow.apply_action(conn, tid, "chenjie", action="report", version=v + 1, note="已接手，正在推进。")
    assert r["stage"] == "progress_review"

    # 转交记录写入事件流水
    events = workflow.list_events(conn, tid)
    assert "transfer" in [e["action"] for e in events]
    transfer_ev = [e for e in events if e["action"] == "transfer"][0]
    assert "王芳" in transfer_ev["note"] and "陈杰" in transfer_ev["note"]


# ---------------------------------------------------------------------------
# 首页数据
# ---------------------------------------------------------------------------

def test_home_data_counts_and_summary(conn):
    tid = _task_working(conn)  # 截止 2026-11-20，王芳经办、李强审核
    today = dt(2026, 11, 15).date()

    # 经办人：待办 1 项
    wf = workflow.home_data(conn, workflow.user_context(conn, "wangfang"), today=today)
    assert wf["counts"]["todo"] == 1 and wf["counts"]["related"] == 0 and wf["counts"]["closed"] == 0
    assert wf["summary"] == "今天要办 1 项，最近一项 11-20 截止。"
    assert wf["todo"][0]["my_action"]["label"] == "填报进度"
    assert [u["id"] for u in wf["upcoming"]] == [tid]  # 5 天内到期 → 近期截止

    # 负责人：事项在他人手中办理 → 出现在“我经手的”，不在待办
    lq = workflow.home_data(conn, workflow.user_context(conn, "liqiang"), today=today)
    assert lq["counts"]["todo"] == 0 and lq["counts"]["related"] == 1 and lq["counts"]["closed"] == 0
    assert lq["summary"] == "当前没有待你处理的事项，1 项正由他人办理中。"

    # 经办人提交进度 → 负责人待办出现“确认进度”
    workflow.apply_action(conn, tid, "wangfang", action="report", version=2, note="已完成一半。")
    lq2 = workflow.home_data(conn, workflow.user_context(conn, "liqiang"), today=today)
    assert lq2["counts"]["todo"] == 1
    assert lq2["todo"][0]["my_action"]["label"] == "确认进度"

    # 逾期事项在待办中排在最前
    overdue = make_task(conn, title="逾期未完成事项", due_on="2026-11-12")
    workflow.apply_action(conn, overdue["id"], "liqiang", action="assign", version=1, assignee_id="chenjie")
    wf2 = workflow.home_data(conn, workflow.user_context(conn, "liqiang"), today=today)
    # 负责人待办里逾期排第一（待确认进度 11-20 也逾期了…这里只检查是否按逾期优先排序）
    todo = wf2["todo"]
    overdue_flags = [d["is_overdue"] for d in todo]
    assert overdue_flags == sorted(overdue_flags, reverse=True)

    # 退回提醒：最新事件为退回且未销号
    workflow.apply_action(conn, tid, "liqiang", action="reject", version=3, note="请补充数据来源")
    wf3 = workflow.home_data(conn, workflow.user_context(conn, "wangfang"), today=today)
    assert len(wf3["rejects"]) == 1
    assert wf3["rejects"][0]["note"] == "请补充数据来源"
    assert wf3["rejects"][0]["action_label"] == "去补充"
    assert wf3["rejects"][0]["href"] == f"/tasks/{tid}/fill?mode=progress"


# ---------------------------------------------------------------------------
# 提醒规则配置
# ---------------------------------------------------------------------------

def test_task_type_reminder_validation(conn):
    rule = workflow.validate_reminder({"period": "weekly", "weekday": 1, "time": "09:00",
                                       "lead_days": 3, "overdue_every_days": 1})
    assert rule == {"period": "weekly", "time": "09:00", "weekday": 1, "lead_days": 3, "overdue_every_days": 1}
    assert workflow.reminder_text(rule) == "每周一 09:00 · 提前 3 天预警 · 逾期每 1 天提醒"

    for bad in (
        {"period": "daily"},
        {"period": "weekly", "weekday": 8},
        {"period": "weekly", "weekday": 1, "time": "25:00"},
        {"period": "monthly", "day": 31},
        {"period": "interval", "every_days": 0},
        {"period": "weekly", "weekday": 1, "lead_days": 61},
    ):
        with pytest.raises(workflow.AppError) as ei:
            workflow.validate_reminder(bad)
        assert err(ei) == (422, "VALIDATION_ERROR")

    # 新增 / 修改 / 停用类型
    created = workflow.create_task_type(conn, "zhangwei", {
        "name": "专项督办", "active": True,
        "reminder_json": {"period": "interval", "every_days": 5, "time": "08:30", "lead_days": 2,
                          "overdue_every_days": 2},
    })
    assert created["name"] == "专项督办" and created["reminder_json"]["every_days"] == 5
    assert "每 5 天 08:30" in created["reminder_text"]

    dup = None
    try:
        workflow.create_task_type(conn, "zhangwei", {"name": "专项督办", "reminder_json": rule})
    except workflow.AppError as exc:
        dup = (exc.status_code, exc.code)
    assert dup == (422, "VALIDATION_ERROR")

    updated = workflow.update_task_type(conn, "zhangwei", created["id"], {"active": False})
    assert updated["active"] is False

    with pytest.raises(workflow.AppError) as ei:
        workflow.create_task_type(conn, "liqiang", {"name": "越权类型", "reminder_json": rule})
    assert err(ei) == (403, "FORBIDDEN")

    # 停用的类型不能用于建单
    with pytest.raises(workflow.AppError) as ei:
        make_task(conn, type_id=created["id"])
    assert err(ei) == (422, "VALIDATION_ERROR")
