"""督办业务核心：状态流转、权限校验、操作记录、统计口径与提醒计划。

- 所有权限判断都在后端完成（页面与 API 共用本模块）。
- 写操作在同一事务内完成：校验 -> 更新事项(version+1) -> 追加事件 -> 写入待发消息。
- 错误统一抛 AppError，由 main.py 转为 401/403/404/409/422 JSON 或错误页。
"""

from __future__ import annotations

import calendar
import hashlib
import json
import re
from datetime import date, datetime, timedelta

from .management import DIRECTORY
from . import config
from . import db, rounds, schedules
from .timeutil import parse_iso, at, iso_to_date, md, now_bj, to_iso, today_bj


# ---------------------------------------------------------------------------
# 错误与字典
# ---------------------------------------------------------------------------

class AppError(Exception):
    def __init__(self, status_code: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra or {}


STAGE_LABELS = {
    "pending_assign": "待指定经办人",
    "working": "推进中",
    "progress_review": "待确认进度",
    "dept_review": "待部门审核",
    "final_review": "待战略经营部复核",
    "closed": "已销号",
    "cancelled": "已作废",
}

TERMINAL_STAGES = ("closed", "cancelled")

DISPLAY_STATUS_LABELS = {
    "open": "推进中",
    "overdue_open": "超期推进中",
    "on_time_closed": "按时关闭",
    "late_closed": "超期关闭",
    "cancelled": "已作废",
}

ACTION_LABELS = {
    "frequency": "调整催报频率",
    "add_sign": "加签", "countersign": "会签", "sign": "签批同意",
    "end_unavailable_sign": "终止失效签批",
    "directory_change": "通讯录调整",
    "create": "建单派发",
    "route_dept": "指定经办部门",
    "assign": "指定经办人",
    "report": "填报进度",
    "confirm_progress": "确认进度",
    "submit_close": "申请闭环",
    "approve_dept": "部门审核通过",
    "approve_final": "复核通过并销号",
    "reject": "退回",
    "transfer": "转交经办人",
    "reassign_reviewer": "改派审核人",
    "amend": "更正事项",
    "cancel": "作废事项",
}

REVIEW_ACTIONS = {"confirm_progress", "approve_dept", "approve_final"}

NOTIFY_KIND_LABELS = {
    "assign_todo": "待指定经办人",
    "helper_notice": "协办知悉",
    "sign_todo": "待签批", "sign_complete": "签批已齐",
    "assigned": "经办人指派",
    "progress_todo": "待确认进度",
    "progress_confirmed": "进度已确认",
    "dept_review_todo": "待部门审核",
    "final_review_todo": "待复核销号",
    "closed_notice": "销号通知",
    "rejected": "退回通知",
    "manual_nudge": "手动催办",
    "reviewer_reassigned": "审核人改派",
    "task_amended": "事项更正",
    "task_cancelled": "事项作废",
    "remind_regular": "定期填报提醒",
    "remind_upcoming": "临期预警",
    "remind_overdue": "逾期提醒",
}

NOTIFY_STATUS_LABELS = {
    "pending": "待发送",
    "sent": "已发送",
    "failed": "发送失败",
    "cancelled": "已取消",
}

ROOT_DEPT_ID = 1
# 组织与权限设置（app_settings 键）：战略经营部普通成员自动可建单派发；高管部门成员自动只读全公司
SETTING_STRATEGY_DEPT = "strategy_dept_id"
SETTING_EXEC_DEPT = "exec_dept_id"
DEFAULT_REMINDER = {
    "period": "weekly", "weekday": 1, "time": "09:00",
    "lead_days": 3, "overdue_every_days": 1,
}


# ---------------------------------------------------------------------------
# 组织、人员与角色
# ---------------------------------------------------------------------------

def unique_nonempty(items) -> list[str]:
    out: list[str] = []
    for x in items:
        if x and x not in out:
            out.append(x)
    return out


def get_user(conn, userid: str) -> dict | None:
    row = conn.execute("SELECT * FROM users WHERE userid = ?", (userid,)).fetchone()
    return dict(row) if row else None


def user_context(conn, userid: str) -> dict | None:
    """汇总当前用户身份：部门、岗位、角色、管理范围。用户不存在或已停用返回 None。"""
    if not isinstance(conn, db.Rehearsal) and not config.pilot_allowed(userid):
        return None
    row = conn.execute("SELECT * FROM users WHERE userid = ?", (userid,)).fetchone()
    if not row or not row["active"]:
        return None
    user = dict(row)
    mems = conn.execute(
        """SELECT m.dept_id, m.is_leader, d.name AS dept_name, d.sort
           FROM memberships m JOIN departments d ON d.dept_id = m.dept_id
           WHERE m.userid = ? AND d.active = 1
           ORDER BY m.is_leader DESC, d.sort, d.dept_id""",
        (userid,),
    ).fetchall()
    dept_ids = [m["dept_id"] for m in mems]
    leader_depts = [m["dept_id"] for m in mems if m["is_leader"]]
    roles_rows = conn.execute("SELECT role, scope_dept_id FROM roles WHERE userid = ?", (userid,)).fetchall()
    role_names: list[str] = []
    reviewer_depts: list[int] = []
    exec_scopes: list[int] = []
    is_admin = False
    is_exec = False
    for r in roles_rows:
        role, scope = r["role"], int(r["scope_dept_id"])
        if role not in role_names:
            role_names.append(role)
        if role == "admin":
            is_admin = True
        elif role == "exec":
            is_exec = True
            exec_scopes.append(scope)
        elif role == "reviewer" and scope > 0:
            reviewer_depts.append(scope)
    # 权限从组织架构自动推导（无需逐人配置角色）：
    # 战略经营部（部门负责人除外）成员可建单派发；高管部门成员只读全公司。
    settings = org_settings(conn)
    strategy_dept_id = settings["strategy_dept_id"]
    is_creator = False
    if strategy_dept_id is not None and any(m["dept_id"] == strategy_dept_id for m in mems):
        is_strategy_leader = any(m["dept_id"] == strategy_dept_id and m["is_leader"] for m in mems)
        is_creator = not is_strategy_leader
    exec_dept_id = settings["exec_dept_id"]
    if exec_dept_id is not None and any(m["dept_id"] == exec_dept_id for m in mems):
        is_exec = True
        exec_scopes.append(0)
        if "exec" not in role_names:
            role_names.append("exec")
    if is_creator and "creator" not in role_names:
        role_names.append("creator")
    is_exec_all = is_exec and (0 in exec_scopes or not exec_scopes)
    managed = sorted(set(leader_depts) | set(reviewer_depts))
    primary = mems[0] if mems else None
    position = user["position"] or ("平台管理员" if is_admin else "经办人")
    # Directory attributes are informational. Never derive pilot permissions from them.
    directory = None
    if config.MDM_PILOTS is not None:
        row = conn.execute(DIRECTORY + """SELECT d.name AS department, h.name AS head, e.name AS executive
            FROM org_staff s JOIN org_units d ON s.unit_code=d.code
            LEFT JOIN org_staff h ON d.head_code=h.employee_code
            LEFT JOIN org_staff e ON d.executive_code=e.employee_code
            WHERE s.wecom_id=? AND s.name=?""", (userid, user["name"])).fetchone()
        directory = dict(row) if row else None
    return {
        "userid": userid,
        "name": user["name"],
        "position": position,
        "directory": directory,
        "dept_id": primary["dept_id"] if primary else None,
        "dept_name": primary["dept_name"] if primary else "",
        "dept_ids": dept_ids,
        "leader_dept_ids": leader_depts,
        "sign_task_ids": [r["task_id"] for r in conn.execute(
            """SELECT s.task_id FROM task_signers s JOIN memberships m
               ON m.userid=s.userid AND m.dept_id=s.dept_id
               JOIN departments d ON m.dept_id=d.dept_id
               WHERE s.userid=? AND s.approved=0 AND m.is_leader=1 AND d.active=1""",
            (userid,)).fetchall()] if not is_exec and not is_admin else [],
        "reviewer_dept_ids": sorted(set(reviewer_depts)),
        "managed_dept_ids": managed,
        "is_admin": is_admin,
        "is_creator": is_creator,
        "can_create": bool(is_admin or is_creator),
        "is_exec": is_exec,
        "is_exec_all": is_exec_all,
        "exec_scopes": sorted(set(s for s in exec_scopes if s > 0)),
        "roles": role_names,
        "display": f"{primary['dept_name'] if primary else ''} / {position}".strip(" /"),
    }


def list_active_admins(conn) -> list[str]:
    rows = conn.execute(
        """SELECT DISTINCT r.userid FROM roles r JOIN users u ON u.userid = r.userid
           WHERE r.role = 'admin' AND u.active = 1 ORDER BY r.userid"""
    ).fetchall()
    return [r["userid"] for r in rows]


def independent(task, uid):
    return uid not in (task["assignee_id"], task["reviewer_id"], task.get("initial_approver"))


def final_reviewers(conn, task):
    return [uid for uid in list_active_admins(conn) if independent(task,uid)]


def handover_candidates(conn, task):
    from . import signatures
    blocked = {task["reviewer_id"], task["assignee_id"]}
    blocked.update(s["userid"] for s in signatures.participants(conn,task["id"]))
    options = []
    for member in reviewer_candidates(conn,task["owner_dept_id"]):
        uid = member["userid"]
        if uid in blocked or not final_reviewers(conn,dict(task,reviewer_id=uid)):
            continue
        user = user_context(conn,uid)
        if not user or (user["is_exec"] and not user["is_admin"]):
            continue
        if task["stage"]=="pending_assign" and not assignee_candidates(conn,task["owner_dept_id"],uid):
            continue
        options.append(member)
    return options


def dept_options(conn) -> list[dict]:
    """可选主办/协办部门（排除公司根节点）。"""
    rows = conn.execute(
        "SELECT dept_id, parent_id, name FROM departments WHERE active = 1 AND dept_id != ? ORDER BY sort, dept_id",
        (ROOT_DEPT_ID,),
    ).fetchall()
    return [dict(r) for r in rows]


def all_dept_options(conn) -> list[dict]:
    """全部启用部门（含公司根节点），用于组织与权限设置（如高管部门）。"""
    rows = conn.execute(
        "SELECT dept_id, parent_id, name FROM departments WHERE active = 1 ORDER BY sort, dept_id"
    ).fetchall()
    return [dict(r) for r in rows]


def _int_or_none(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _dept_name(conn, dept_id: int | None) -> str:
    if dept_id is None:
        return ""
    row = conn.execute("SELECT name FROM departments WHERE dept_id = ?", (dept_id,)).fetchone()
    return row["name"] if row else ""


def org_settings(conn) -> dict:
    """组织口径：战略经营部与高管部门（权限仍由通讯录成员关系自动推导）。

    - strategy_dept_id：未设置时按部门名称含“战略经营”自动识别；
    - exec_dept_id：未设置或留空表示不指定高管部门。
    """
    rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
    vals = {r["key"]: r["value"] for r in rows}
    strategy = _int_or_none(vals.get(SETTING_STRATEGY_DEPT))
    if strategy is None:
        row = conn.execute(
            """SELECT dept_id FROM departments
               WHERE active = 1 AND dept_id != ? AND name LIKE '%战略经营%'
               ORDER BY dept_id LIMIT 1""",
            (ROOT_DEPT_ID,),
        ).fetchone()
        strategy = int(row["dept_id"]) if row else None
    exec_dept = _int_or_none(vals.get(SETTING_EXEC_DEPT)) if SETTING_EXEC_DEPT in vals else None
    return {
        "strategy_dept_id": strategy,
        "exec_dept_id": exec_dept,
        "strategy_dept_name": _dept_name(conn, strategy),
        "exec_dept_name": _dept_name(conn, exec_dept),
    }


def update_org_settings(conn, actor_id: str, data: dict) -> dict:
    """管理员维护组织口径（战略经营部 / 高管部门）；逐个成员的角色不再手工配置。"""
    actor = user_context(conn, actor_id)
    if not actor:
        raise AppError(401, "UNAUTHENTICATED", "请先登录")
    if not actor["is_admin"]:
        raise AppError(403, "FORBIDDEN", "仅战略经营部管理员可修改组织与权限设置")
    if not isinstance(data, dict):
        raise AppError(422, "VALIDATION_ERROR", "请求体格式不正确")
    strategy_id = _int_or_none(data.get("strategy_dept_id"))
    if strategy_id is None:
        raise AppError(422, "VALIDATION_ERROR", "请选择战略经营部")
    row = conn.execute(
        "SELECT dept_id FROM departments WHERE dept_id = ? AND active = 1", (strategy_id,)
    ).fetchone()
    if not row or strategy_id == ROOT_DEPT_ID:
        raise AppError(422, "VALIDATION_ERROR", "战略经营部必须是有效的部门")
    raw_exec = data.get("exec_dept_id")
    exec_id: int | None = None
    if raw_exec not in (None, "", 0, "0"):
        exec_id = _int_or_none(raw_exec)
        if exec_id is None:
            raise AppError(422, "VALIDATION_ERROR", "高管部门参数不正确")
        row = conn.execute(
            "SELECT dept_id FROM departments WHERE dept_id = ? AND active = 1", (exec_id,)
        ).fetchone()
        if not row:
            raise AppError(422, "VALIDATION_ERROR", "高管部门必须是有效的部门")
    with db.tx(conn):
        if exec_id and conn.execute(
            """SELECT 1 FROM task_signers s JOIN memberships m ON s.userid=m.userid
               WHERE m.dept_id=? LIMIT 1""", (exec_id,)
        ).fetchone():
            raise AppError(409, "SIGN_ACTIVE", "该部门有成员参与签批，请先完成审核或退回事项再调整高管部门")
        conn.execute(
            """INSERT INTO app_settings (key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            (SETTING_STRATEGY_DEPT, str(strategy_id)),
        )
        conn.execute(
            """INSERT INTO app_settings (key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            (SETTING_EXEC_DEPT, "" if exec_id is None else str(exec_id)),
        )
    return org_settings(conn)


def dept_members(conn, dept_id: int) -> list[dict]:
    rows = conn.execute(
        """SELECT u.userid, u.name, u.position, m.is_leader
           FROM memberships m JOIN users u ON u.userid = m.userid
           WHERE m.dept_id = ? AND u.active = 1 ORDER BY m.is_leader DESC, u.userid""",
        (dept_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def assignee_candidates(conn, dept_id: int, reviewer_id: str) -> list[dict]:
    exec_dept = org_settings(conn)["exec_dept_id"]
    rows = conn.execute("""SELECT u.userid,u.name,u.position,m.is_leader FROM memberships m
        JOIN users u ON u.userid=m.userid JOIN departments d ON d.dept_id=m.dept_id
        WHERE m.dept_id=? AND u.active=1 AND d.active=1 AND u.userid<>? AND (
          EXISTS (SELECT 1 FROM roles r WHERE r.userid=u.userid AND r.role='admin') OR
          (NOT EXISTS (SELECT 1 FROM roles r WHERE r.userid=u.userid AND r.role='exec')
           AND NOT EXISTS (SELECT 1 FROM memberships e WHERE e.userid=u.userid AND e.dept_id=?)))
        ORDER BY m.is_leader DESC,u.userid""", (dept_id,reviewer_id,exec_dept)).fetchall()
    if config.MDM_LIVE and not isinstance(conn, db.Rehearsal):
        admins = set(list_active_admins(conn)) - {reviewer_id}
        return [dict(r) for r in rows if not r["is_leader"] and admins - {r["userid"]}]
    return [dict(r) for r in rows]


def reviewer_candidates(conn, dept_id: int) -> list[dict]:
    """可担任该部门审核人的成员：部门在职成员 + 该部门指定审核人（去重，与 _active_dept_member 口径一致）。"""
    members = dept_members(conn, dept_id)
    seen = {m["userid"] for m in members}
    rows = conn.execute(
        """SELECT u.userid, u.name, u.position FROM roles r JOIN users u ON u.userid = r.userid
           WHERE r.role = 'reviewer' AND r.scope_dept_id = ? AND u.active = 1 ORDER BY u.userid""",
        (dept_id,),
    ).fetchall()
    for r in rows:
        if r["userid"] not in seen:
            members.append({"userid": r["userid"], "name": r["name"], "position": r["position"], "is_leader": 0})
    return members


def helper_recipients(conn, dept_id: int) -> list[dict]:
    """协办只知会，允许同部门多位负责人同时接收。"""
    leaders = [m for m in dept_members(conn, dept_id) if m["is_leader"]]
    if leaders:
        return leaders
    designated = resolve_reviewer(conn, dept_id)
    return [designated] if designated else []


def resolve_reviewer(conn, dept_id: int) -> dict | None:
    """确定部门审核人（主办负责人）：
    1) 部门恰有一位在职负责人 -> 该负责人；
    2) 负责人缺失或多位 -> 取管理员在配置中指定的审核人（roles.reviewer + scope_dept_id）；
    3) 仍无法确定 -> None（建单时阻止派发）。
    返回 {"userid","name","source"} 或 None。
    """
    leaders = conn.execute(
        """SELECT u.userid, u.name FROM memberships m JOIN users u ON u.userid = m.userid
           WHERE m.dept_id = ? AND m.is_leader = 1 AND u.active = 1 ORDER BY u.userid""",
        (dept_id,),
    ).fetchall()
    if len(leaders) == 1:
        return {"userid": leaders[0]["userid"], "name": leaders[0]["name"], "source": "leader"}
    designated = conn.execute(
        """SELECT u.userid, u.name FROM roles r JOIN users u ON u.userid = r.userid
           WHERE r.role = 'reviewer' AND r.scope_dept_id = ? AND u.active = 1 ORDER BY u.userid""",
        (dept_id,),
    ).fetchall()
    if len(designated) == 1:
        return {"userid": designated[0]["userid"], "name": designated[0]["name"], "source": "designated"}
    return None


DIGITAL_GROUP_ID = -46  # Only a form choice, never a department foreign key.
DIGITAL_GROUP = "数智化工作组"
OFFICE_NAMES = ("党委办公室（综合办公室）", "综合办公室")
GROUP_MEMBERS = OFFICE_NAMES + ("数字科技部","风险管理部","财务管理部","战略经营部","人力资源部","党委组织部（人力资源部）")


def group_office(depts):
    offices = [d["dept_id"] for d in depts if d["name"] in OFFICE_NAMES]
    return offices[0] if len(offices) == 1 else None


def route_choices(conn, helpers):
    choices = []
    for d in dept_options(conn):
        did = d["dept_id"]
        if did in helpers:
            continue
        rv = resolve_reviewer(conn,did)
        if not rv:
            continue
        ctx = user_context(conn,rv["userid"])
        if not ctx or (ctx["is_exec"] and not ctx["is_admin"]):
            continue
        if not assignee_candidates(conn,did,rv["userid"]):
            continue
        choices.append(dict(d, reviewer=rv["userid"], reviewer_name=rv["name"]))
    return sorted(choices,key=lambda d: d["name"] not in GROUP_MEMBERS)


def waiting_department(task):
    return task["stage"] == "pending_assign" and "group_office_id" in task.keys() and bool(task["group_office_id"]) and not task["routed_at"]


def stage_name(task):
    return "待指定经办部门" if waiting_department(task) else STAGE_LABELS[task["stage"]]


def dept_reviewer_map(conn) -> dict[int, dict | None]:
    out: dict[int, dict | None] = {}
    for d in dept_options(conn):
        out[d["dept_id"]] = resolve_reviewer(conn, d["dept_id"])
    return out


def org_search(conn, dept_id: int | None = None, q: str | None = None) -> dict:
    q = (q or "").strip()
    depts = db.rows_to_dicts(conn.execute(
        "SELECT dept_id, parent_id, name FROM departments WHERE active = 1 ORDER BY sort, dept_id"
    ).fetchall())
    sql = """SELECT DISTINCT u.userid, u.name, u.position,
                    (SELECT GROUP_CONCAT(m2.dept_id) FROM memberships m2 WHERE m2.userid = u.userid) AS dept_ids,
                    (SELECT MAX(m3.is_leader) FROM memberships m3 WHERE m3.userid = u.userid) AS is_leader
             FROM users u JOIN memberships m ON m.userid = u.userid
             WHERE u.active = 1"""
    params: list = []
    if dept_id is not None:
        sql += " AND m.dept_id = ?"
        params.append(dept_id)
    if q:
        sql += " AND (u.name LIKE ? OR u.userid LIKE ?)"
        params.extend([f"%{q}%", f"%{q}%"])
    sql += " ORDER BY u.userid"
    users = []
    for r in conn.execute(sql, params).fetchall():
        users.append({
            "userid": r["userid"], "name": r["name"], "position": r["position"],
            "dept_ids": [int(x) for x in (r["dept_ids"] or "").split(",") if x],
            "is_leader": bool(r["is_leader"]),
        })
    if q:
        depts = [d for d in conn.execute(
            "SELECT dept_id, parent_id, name FROM departments WHERE active = 1 AND name LIKE ? ORDER BY sort, dept_id",
            (f"%{q}%",),
        ).fetchall()]
        depts = [dict(d) for d in depts]
    return {"departments": depts, "users": users}


# ---------------------------------------------------------------------------
# 权限
# ---------------------------------------------------------------------------

def visibility_clause(conn, user: dict) -> tuple[str, list]:
    """列表/统计可见范围（t 为 tasks 别名）。返回 (sql, params)。"""
    if user["is_admin"] or user["is_exec_all"]:
        return "1=1", []
    depts = sorted(set(user["managed_dept_ids"]) | set(user["exec_scopes"]))
    ors = ["(t.reviewer_id = ? AND (" + REVIEWER_VALID + "))",
           "(t.assignee_id = ? AND (" + ASSIGNEE_VALID + "))", "t.created_by = ?"]
    if user.get("sign_task_ids"):
        ors.append("t.id IN (" + ",".join(str(int(i)) for i in user["sign_task_ids"]) + ")")
    params: list = [user["userid"], user["userid"], user["userid"]]
    if depts:
        ph = ",".join("?" * len(depts))
        ors.append(f"t.owner_dept_id IN ({ph})")
        params.extend(depts)
        ors.append(f"EXISTS (SELECT 1 FROM task_helpers h WHERE h.task_id = t.id AND h.dept_id IN ({ph}))")
        params.extend(depts)
    return "(" + " OR ".join(ors) + ")", params


def related_clause(conn, user: dict) -> tuple[str, list]:
    """与本人有关的事项：本人是审核人/经办人/建单人，或本人负责（含指定审核）的部门主办/协办。

    战略经营部管理员还可见全部待派发、待复核事项及本人实际经手的事项。
    """
    depts = sorted(set(user["managed_dept_ids"]) | set(user["exec_scopes"]))
    ors = ["(t.reviewer_id = ? AND (" + REVIEWER_VALID + "))",
           "(t.assignee_id = ? AND (" + ASSIGNEE_VALID + "))", "t.created_by = ?"]
    if user.get("sign_task_ids"):
        ors.append("t.id IN (" + ",".join(str(int(i)) for i in user["sign_task_ids"]) + ")")
    params: list = [user["userid"], user["userid"], user["userid"]]
    if depts:
        ph = ",".join("?" * len(depts))
        ors.append(f"t.owner_dept_id IN ({ph})")
        params.extend(depts)
        ors.append(f"EXISTS (SELECT 1 FROM task_helpers h WHERE h.task_id = t.id AND h.dept_id IN ({ph}))")
        params.extend(depts)
    sql = "(" + " OR ".join(ors) + ")"
    if user.get("is_admin"):
        sql = (f"({sql} OR t.stage IN ('pending_assign', 'final_review') "
               "OR EXISTS (SELECT 1 FROM events e WHERE e.task_id=t.id AND e.actor_id=?))")
        params.append(user["userid"])
    return sql, params


CLOSE_REJECT_STAGES = ("dept_review", "final_review")
# 同轮内忽略说明类动作，实质变更的轮次分界由 task_rounds 决定。
NEUTRAL_MODE_ACTIONS = ("frequency", "directory_change", "amend", "reassign_reviewer", "transfer")


def fill_mode_for_event(last_event: dict | None) -> str:
    """退回后的填报模式：闭环材料被退回走 close，进度退回走 progress。"""
    if last_event and last_event.get("action") == "reject" and last_event.get("from_stage") in CLOSE_REJECT_STAGES:
        return "close"
    return "progress"


def fill_href(task_id: int, last_event: dict | None) -> str:
    return f"/tasks/{task_id}/fill?mode={fill_mode_for_event(last_event)}"


def pending_reject_event(mode_event: dict | None, stage: str) -> dict | None:
    """当前是否仍处于“退回待补充”：最近一条推进类事件为退回，且事项未销号、未作废。

    调用者仅传入本轮推进事件。仅改期、订正错字和改派审核人不会重启办理。
    """
    if not mode_event or stage in TERMINAL_STAGES:
        return None
    return mode_event if mode_event.get("action") == "reject" else None


FILL_NOTIFY_KINDS = ("assigned", "progress_confirmed", "rejected")
REVIEW_NOTIFY_KINDS = ("progress_todo", "dept_review_todo", "final_review_todo")
REMIND_NOTIFY_KINDS = ("remind_regular", "remind_upcoming", "remind_overdue")
# 待办类通知只在对应阶段有效；阶段推进后尚未发出的旧待办通知作废，不再发送
TODO_STAGE_BY_KIND = {
    "assign_todo": "pending_assign",
    "progress_todo": "progress_review",
    "dept_review_todo": "dept_review",
    "final_review_todo": "final_review",
}


def can_view_stats(user: dict | None) -> bool:
    """与统计页同一口径：管理员、高管，或有管理范围的负责人 / 指定审核人。"""
    if not user:
        return False
    return bool(user.get("is_admin") or user.get("is_exec") or user.get("managed_dept_ids"))


def notification_path(conn, task: dict, recipient_id: str, kind: str,
                      last_event: dict | None = None) -> str:
    """按待办类型给出消息落地路径：填写 / 审核 / 统计，其余回事项详情。

    鉴权仍由对应页面在后端判定；这里只选择接收人打开后应办理或查看的页面。
    """
    tid = int(task["id"])
    stage = task["stage"]
    user = user_context(conn, recipient_id)
    detail = f"/tasks/{tid}"
    review = f"/tasks/{tid}/review"
    pending_reject = None
    if stage == "working":
        mode_event = _last_meaningful_events_map(conn, [tid]).get(tid)
        pending_reject = pending_reject_event(mode_event, stage)
    fill = fill_href(tid, pending_reject)

    if user and tid in user.get("sign_task_ids",[]):
        return review
    if task.get("sign_pending") and kind in REMIND_NOTIFY_KINDS:
        return detail
    if stage == "final_review" and (not user or "approve_final" not in allowed_actions(conn,user,task)) and kind != "closed_notice":
        return detail
    if kind in FILL_NOTIFY_KINDS:
        # 填写类通知只在推进中落到填写页；转交发生在审核阶段时回详情页，避免填写页再跳转
        return fill if stage == "working" else detail
    if kind in REVIEW_NOTIFY_KINDS:
        return review
    if kind == "closed_notice":
        return "/stats" if can_view_stats(user) else detail
    if kind in REMIND_NOTIFY_KINDS or kind in ("reviewer_reassigned", "task_amended", "manual_nudge"):
        if stage == "working" and task.get("assignee_id") == recipient_id:
            return fill
        if stage in ("progress_review", "dept_review") and task.get("reviewer_id") == recipient_id:
            return review
        if stage == "final_review" and user and user.get("is_admin"):
            return review
        return detail
    return detail


def notification_link(conn, task: dict, recipient_id: str, kind: str,
                      last_event: dict | None = None) -> str:
    return config.BASE_URL + notification_path(conn, task, recipient_id, kind, last_event)


def notification_fallback_link(conn, task: dict, recipient_id: str) -> str:
    """说明类通知（如“不再担任审核人 / 经办人”）的落地链接：仍可查看进入详情，否则回首页。"""
    user = user_context(conn, recipient_id)
    if user and can_view_task(conn, user, task):
        return config.BASE_URL + f"/tasks/{int(task['id'])}"
    return config.BASE_URL + "/"


def pending_assign_count(conn, user: dict | None = None) -> int:
    """管理员可见的待指定经办人数量；非管理员返回 0。"""
    if user is not None and not user.get("is_admin"):
        return 0
    return int(conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE stage = 'pending_assign'").fetchone()["c"])


def can_view_task(conn, user: dict, task: dict, helper_ids: list[int] | None = None) -> bool:
    if user["is_admin"] or user["is_exec_all"]:
        return True
    uid = user["userid"]
    if ((task["reviewer_id"] == uid and task.get("reviewer_active",1))
            or (task["assignee_id"] == uid and task.get("assignee_active",1))
            or task["created_by"] == uid or task["id"] in user.get("sign_task_ids",[])):
        return True
    if helper_ids is None:
        helper_ids = get_helper_dept_ids(conn, task["id"])
    scopes = set(user["managed_dept_ids"]) | set(user["exec_scopes"])
    if scopes and (task["owner_dept_id"] in scopes or any(h in scopes for h in helper_ids)):
        return True
    return False


def stats_scope_depts(conn, user: dict) -> list[int] | None:
    """统计/台账可查看的部门范围：None=全部；list=限定这些主办部门。"""
    if user["is_admin"] or user["is_exec_all"]:
        return None
    return sorted(set(user["managed_dept_ids"]) | set(user["exec_scopes"]))


def _actor_role_ok(user: dict, task: dict, action: str) -> bool:
    uid = user["userid"]
    if user["is_exec"] and not user["is_admin"]:
        return False
    is_rev = task["reviewer_id"] == uid and task.get("reviewer_active",1)
    if action == "reject" and task["id"] in user.get("sign_task_ids",[]):
        return True
    is_admin = user["is_admin"]
    if action in ("assign","route_dept"):
        return is_rev
    if action in ("report", "submit_close"):
        return task["assignee_id"] == uid and bool(task.get("assignee_active",1))
    if action in ("confirm_progress", "approve_dept"):
        return is_rev
    if action == "approve_final":
        return is_admin
    if action == "reject":
        if task["stage"] in ("progress_review", "dept_review"):
            return is_rev
        if task["stage"] == "final_review":
            return is_admin
        return is_rev or is_admin  # 阶段不可退回时：有审核身份则报 409，否则 403
    if action in ("transfer", "reassign_reviewer", "amend", "cancel"):
        return is_admin
    return False


ROLE_FORBIDDEN_MSG = {
    "route_dept": "仅当前工作组办公室负责人可指定经办部门",
    "assign": "仅主办部门负责人可指定经办人",
    "report": "仅经办人可填报进度",
    "submit_close": "仅经办人可申请闭环",
    "confirm_progress": "仅主办部门负责人可确认进度",
    "approve_dept": "仅主办部门负责人可审核闭环",
    "approve_final": "仅战略经营部可复核销号",
    "reject": "仅当前环节审核人可退回",
    "transfer": "仅战略经营部管理员可转交",
    "reassign_reviewer": "仅战略经营部管理员可改派审核人",
    "amend": "仅战略经营部管理员可更正事项",
    "cancel": "仅战略经营部管理员可作废事项",
}


def allowed_actions(conn, user: dict, task: dict) -> list[str]:
    """当前用户在当前事项、当前阶段可执行的动作。"""
    stage = task["stage"]
    out: list[str] = []
    if stage in TERMINAL_STAGES:
        return out
    if user["is_exec"] and not user["is_admin"]:
        return []
    if task["id"] in user.get("sign_task_ids",[]):
        return ["sign","reject"]
    if task["reviewer_id"] == user["userid"] and task.get("reviewer_active",1):
        if stage == "pending_assign":
            out.append("route_dept" if waiting_department(task) else "assign")
        elif stage == "progress_review":
            out += ["confirm_progress", "reject"]
        elif stage == "dept_review":
            out += ["approve_dept", "reject"]
    if task["assignee_id"] == user["userid"] and stage == "working" and task.get("assignee_active",1):
        out += ["report", "submit_close"]
    if user["is_admin"]:
        if stage == "final_review" and independent(task,user["userid"]):
            out += ["approve_final", "reject"]
        if task.get("assignee_id") and not task.get("assignee_active", 1):
            out.append("transfer")
        out += ["reassign_reviewer", "amend", "cancel"]
    if task.get("sign_pending") or (task.get("assignee_id") and not task.get("assignee_active",1)):
        out = [a for a in out if a not in ("approve_dept","approve_final","confirm_progress")]
    return out


def can_transfer_task(task: dict) -> bool:
    return bool(task.get("assignee_id")) and task["stage"] not in TERMINAL_STAGES and not task.get("assignee_active", 1)



_NUDGE_ACTION = {"working": "report", "pending_assign": "assign",
                 "progress_review": "confirm_progress", "dept_review": "approve_dept"}


def nudge_target(task):
    if task.get("sign_pending") or can_transfer_task(task) or task["stage"] not in _NUDGE_ACTION:
        return None
    role = "assignee" if task["stage"] == "working" else "reviewer"
    return task.get(role + "_id") if task.get(role + "_active") else None


def can_nudge(user, task):
    target = nudge_target(task)
    return bool(target and target != user["userid"] and
                (user["is_admin"] or (user["is_creator"] and not user["is_exec"]
                                      and task["created_by"] == user["userid"])) and
                (config.MDM_LIVE or config.MDM_PILOTS is None))


def nudge_unavailable(conn, task, rid):
    if not rid or rid != nudge_target(task):
        return "当前无法催办"
    if waiting_department(task):
        if not route_choices(conn, get_helper_dept_ids(conn, task["id"])):
            return "暂无可指定的经办部门"
    elif task["stage"] == "pending_assign" and not assignee_candidates(conn, task["owner_dept_id"], rid):
        return "暂无可指派人员"
    recipient = user_context(conn, rid)
    if not recipient or ("route_dept" if waiting_department(task) else _NUDGE_ACTION[task["stage"]]) not in allowed_actions(conn, recipient, task):
        return "当前人员无法办理，请先核对人员交接"
    return None


def prepare_nudges(conn, items):
    from . import jobs
    candidates = [t for t in items if t["can_nudge"]]
    if not candidates:
        return
    paused = jobs.delivery_block(conn)
    reasons = {}
    for task in candidates:
        rid = nudge_target(task)
        key = (rid, task["stage"], task["owner_dept_id"])
        if key not in reasons:
            reasons[key] = paused or nudge_unavailable(conn, task, rid)
        if reasons[key]:
            task["can_nudge"] = False
            task["nudge_reason"] = reasons[key]
            task["nudge_transfer"] = not paused


def nudge_round(conn, tid):
    # A return to the same stage starts a new turn. Deadline edits do not.
    row = conn.execute("""SELECT MAX(id) AS eid FROM events WHERE task_id=?
        AND (from_stage<>to_stage OR action IN ('transfer','reassign_reviewer','reject','route_dept'))""",
        (tid,)).fetchone()
    return max(row["eid"] or 0, rounds.boundary(conn, tid))


def nudge(conn, task_id, uid, version, now=None):
    from . import jobs
    from uuid import uuid4

    with db.tx(conn):
        now = now or now_bj()
        user = user_context(conn, uid)
        task = get_task_row_or_404(conn, task_id)
        if not user or not can_view_task(conn, user, task):
            raise AppError(403, "FORBIDDEN", "无权催办")
        if type(version) is not int or version != task["version"]:
            raise AppError(409, "STALE_TASK", "事项已更新，请刷新后重试")
        if not can_nudge(user, task):
            raise AppError(403, "FORBIDDEN", "当前无法催办")
        rid = nudge_target(task)
        block = jobs.delivery_block(conn) or nudge_unavailable(conn, task, rid)
        if block:
            raise AppError(409, "NUDGE_BLOCKED", block)
        turn = nudge_round(conn, task_id)
        prefix = f"nudge:{task_id}:{version}:"
        previous = conn.execute("""SELECT status,sent_at FROM notifications
            WHERE task_id=? AND recipient_id=? AND kind='manual_nudge' AND (
              (status IN ('pending','failed') AND dedup_key LIKE ?) OR
              (status='sent' AND sent_at>? AND dedup_key LIKE ?))
            ORDER BY id DESC LIMIT 1""",
            (task_id, rid, prefix+"%", to_iso(now-timedelta(minutes=5)),
             f"nudge:{task_id}:%:{turn}:%")).fetchone()
        if previous:
            message = "催办正在排队或重试，请勿重复提交"
            if previous["status"] == "sent":
                sent = parse_iso(previous["sent_at"])
                retry = sent + timedelta(minutes=5)
                message = f"上次发送 {sent:%H:%M:%S}，{retry:%H:%M:%S} 后可再次催办"
            return {"queued": False, "message": message}
        link = notification_link(conn, task, rid, "manual_nudge")
        content = _msg(task, f"【催办】{user['name']}提醒您及时处理。当前环节：{stage_name(task)}。", link)
        if not enqueue_notification(conn, task_id=task_id, recipient_id=rid, kind="manual_nudge",
                                    content=content, link=link, dedup_key=f"{prefix}{turn}:{uuid4().hex}", now=now):
            raise AppError(409, "NUDGE_BLOCKED", "接收账号不可用，请核对账号权限")
        name, role = ((task["assignee_name"], "经办人") if task["stage"] == "working"
                      else (task["reviewer_name"], "部门负责人"))
        return {"queued": True, "message": f"已加入发送队列，提醒{name}（{role}）。"}


def is_open_task(task: dict) -> bool:
    return task.get("stage") not in TERMINAL_STAGES


# ---------------------------------------------------------------------------
# 事项读取与展示
# ---------------------------------------------------------------------------

ASSIGNEE_VALID = """EXISTS (SELECT 1 FROM memberships m JOIN departments dep ON dep.dept_id=m.dept_id
    WHERE m.userid=t.assignee_id AND dep.active=1 AND m.dept_id=t.owner_dept_id)"""
REVIEWER_VALID = """NOT EXISTS (SELECT 1 FROM reviewer_holds rh WHERE rh.task_id=t.id) AND (EXISTS (SELECT 1 FROM memberships m JOIN departments dep ON dep.dept_id=m.dept_id
    WHERE m.userid=t.reviewer_id AND dep.active=1 AND m.dept_id=t.owner_dept_id)
    OR EXISTS (SELECT 1 FROM roles rr WHERE rr.userid=t.reviewer_id AND rr.role='reviewer'
        AND rr.scope_dept_id=t.owner_dept_id))"""
_TASK_SELECT = f"""
SELECT t.*, gr.office_id AS group_office_id, gr.routed_at, tt.name AS type_name, COALESCE(ts.rule_json,tt.reminder_json) AS type_reminder_json,
       ts.source AS schedule_source,ts.anchor_at AS schedule_start,ts.effective_at AS schedule_effective,
       CASE WHEN t.stage IN ('final_review','closed') THEN (
         SELECT e.actor_id FROM events e WHERE e.task_id=t.id AND e.action='approve_dept'
           AND e.id>COALESCE((SELECT MAX(x.id) FROM events x WHERE x.task_id=t.id
               AND x.action IN ('submit_close','reject','transfer')),0)
         ORDER BY e.id DESC LIMIT 1) END AS initial_approver,
       d.name AS owner_dept_name, d.sort AS owner_dept_sort,
       ru.name AS reviewer_name, CASE WHEN ru.active=1 AND {REVIEWER_VALID} AND
         (t.assignee_id IS NULL OR t.reviewer_id<>t.assignee_id) THEN 1 ELSE 0 END AS reviewer_active,
       au.name AS assignee_name, CASE WHEN au.active=1 AND {ASSIGNEE_VALID} THEN 1 ELSE 0 END AS assignee_active,
       (SELECT COUNT(*) FROM task_signers sg WHERE sg.task_id=t.id AND sg.approved=0) AS sign_pending
FROM tasks t
LEFT JOIN digital_routes gr ON gr.task_id=t.id
JOIN task_types tt ON tt.id = t.type_id
LEFT JOIN task_schedules ts ON ts.task_id=t.id
JOIN departments d ON d.dept_id = t.owner_dept_id
JOIN users ru ON ru.userid = t.reviewer_id
LEFT JOIN users au ON au.userid = t.assignee_id
"""


def _fetch_task_row(conn, task_id: int) -> dict | None:
    row = conn.execute(_TASK_SELECT + " WHERE t.id = ?", (task_id,)).fetchone()
    return dict(row) if row else None


def get_task_row_or_404(conn, task_id: int) -> dict:
    task = _fetch_task_row(conn, task_id)
    if not task:
        raise AppError(404, "TASK_NOT_FOUND", "事项不存在")
    return task


def get_helper_dept_ids(conn, task_id: int) -> list[int]:
    rows = conn.execute("SELECT dept_id FROM task_helpers WHERE task_id = ? ORDER BY dept_id", (task_id,)).fetchall()
    return [r["dept_id"] for r in rows]


def get_helper_depts(conn, task_id: int) -> list[dict]:
    rows = conn.execute(
        """SELECT h.dept_id, d.name FROM task_helpers h JOIN departments d ON d.dept_id = h.dept_id
           WHERE h.task_id = ? ORDER BY d.sort, d.dept_id""",
        (task_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def _helpers_map(conn, task_ids: list[int]) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {}
    if not task_ids:
        return out
    ph = ",".join("?" * len(task_ids))
    rows = conn.execute(
        f"""SELECT h.task_id, h.dept_id, d.name FROM task_helpers h
            JOIN departments d ON d.dept_id = h.dept_id
            WHERE h.task_id IN ({ph}) ORDER BY d.sort, d.dept_id""",
        task_ids,
    ).fetchall()
    for r in rows:
        out.setdefault(r["task_id"], []).append({"dept_id": r["dept_id"], "name": r["name"]})
    return out


def _last_events_map(conn, task_ids: list[int]) -> dict[int, dict]:
    out: dict[int, dict] = {}
    if not task_ids:
        return out
    ph = ",".join("?" * len(task_ids))
    rows = conn.execute(
        f"""SELECT e.*, u.name AS actor_name FROM events e JOIN users u ON u.userid = e.actor_id
            WHERE e.id IN (SELECT MAX(id) FROM events WHERE task_id IN ({ph}) GROUP BY task_id)""",
        task_ids,
    ).fetchall()
    for r in rows:
        out[r["task_id"]] = dict(r)
    return out


def _last_meaningful_events_map(conn, task_ids: list[int]) -> dict[int, dict]:
    """每个事项当前办理轮次的最近一条推进类事件。"""
    out: dict[int, dict] = {}
    if not task_ids:
        return out
    ph = ",".join("?" * len(task_ids))
    skip = ",".join("?" * len(NEUTRAL_MODE_ACTIONS))
    rows = conn.execute(
        f"""SELECT e.*, u.name AS actor_name FROM events e JOIN users u ON u.userid = e.actor_id
            WHERE e.id IN (
                SELECT MAX(e2.id) FROM events e2
                WHERE e2.task_id IN ({ph}) AND e2.action NOT IN ({skip})
                  AND NOT EXISTS (SELECT 1 FROM task_rounds r
                                  WHERE r.task_id=e2.task_id AND r.event_id>=e2.id)
                GROUP BY e2.task_id
            )""",
        [*task_ids, *NEUTRAL_MODE_ACTIONS],
    ).fetchall()
    for r in rows:
        out[r["task_id"]] = dict(r)
    return out


def reminder_rule(task_or_type: dict) -> dict:
    raw = task_or_type.get("type_reminder_json") or task_or_type.get("reminder_json") or "{}"
    if isinstance(raw, str):
        try:
            rule = json.loads(raw)
        except (ValueError, TypeError):
            rule = {}
    else:
        rule = dict(raw or {})
    merged = dict(DEFAULT_REMINDER)
    merged.update({k: v for k, v in rule.items() if v is not None})
    return merged


def is_annual(task):
    rule = reminder_rule(task)
    return rule.get("annual_followup") is True and rule.get("period") != "deadline"


def monthly_confirmed(conn, task, day):
    if task["stage"] != "working" or reminder_rule(task)["period"]=="deadline":
        return False
    start = rounds.boundary(conn,task["id"])
    last = conn.execute("""SELECT action,created_at FROM events WHERE task_id=? AND id>?
        AND action IN ('report','confirm_progress','reject','transfer','assign','submit_close')
        AND substr(created_at,1,10)<=? ORDER BY id DESC LIMIT 1""",
        (task["id"],start,day.isoformat())).fetchone()
    if not last or last["action"] != "confirm_progress":
        return False
    rule=reminder_rule(task)
    report=schedules.last_report(conn,task)
    return bool(report and report["actor_id"]==task["assignee_id"] and
                schedules.report_label(conn,task,rule)==schedules.period(rule,day,schedules.anchor(task)))


def deadline_info(task: dict, today: date | None = None) -> dict:
    """展示状态与期限提示（逾期红 / 临期橙由 class 控制）。"""
    today = today or today_bj()
    due = date.fromisoformat(task["due_on"])
    stage = task["stage"]
    rule = reminder_rule(task)
    lead_days = int(rule.get("lead_days", 3) or 0)
    if stage == "cancelled":
        return {"display_status": "cancelled", "display_status_label": "已作废",
                "deadline_class": "normal", "deadline_text": "已作废",
                "overdue_days": 0, "days_left": None, "closed_date": None, "closed_late_days": None}
    if stage == "closed" and task.get("closed_at"):
        cdate = iso_to_date(task["closed_at"])
        late = (cdate - due).days
        if late <= 0:
            return {"display_status": "on_time_closed", "display_status_label": "按时关闭",
                    "deadline_class": "closed-ok", "deadline_text": "按时关闭",
                    "overdue_days": 0, "days_left": None, "closed_date": cdate.isoformat(),
                    "closed_late_days": 0}
        return {"display_status": "late_closed", "display_status_label": "超期关闭",
                "deadline_class": "closed-late", "deadline_text": f"超期 {late} 天关闭",
                "overdue_days": 0, "days_left": None, "closed_date": cdate.isoformat(),
                "closed_late_days": late}
    delta = (due - today).days
    if delta < 0:
        return {"display_status": "overdue_open", "display_status_label": "超期推进中",
                "deadline_class": "overdue", "deadline_text": f"已逾期 {-delta} 天",
                "overdue_days": -delta, "days_left": delta, "closed_date": None, "closed_late_days": None}
    if delta == 0:
        return {"display_status": "open", "display_status_label": "推进中",
                "deadline_class": "urgent", "deadline_text": "今天到期",
                "overdue_days": 0, "days_left": 0, "closed_date": None, "closed_late_days": None}
    if delta <= lead_days:
        return {"display_status": "open", "display_status_label": "推进中",
                "deadline_class": "near", "deadline_text": f"剩 {delta} 天 · 临期",
                "overdue_days": 0, "days_left": delta, "closed_date": None, "closed_late_days": None}
    return {"display_status": "open", "display_status_label": "推进中",
            "deadline_class": "normal", "deadline_text": f"剩 {delta} 天",
            "overdue_days": 0, "days_left": delta, "closed_date": None, "closed_late_days": None}


def primary_action(user: dict, task: dict, allowed: list[str], pending_reject: dict | None = None) -> dict:
    """给首页每一行一个明确动作（文案 + 跳转）。"""
    tid = task["id"]
    if "sign" in allowed:
        return {"action":"sign","label":"待我签批","href":f"/tasks/{tid}/review","primary":True}
    if "route_dept" in allowed:
        return {"action":"route_dept","label":"指定经办部门","href":f"/tasks/{tid}#action","primary":True}
    if "assign" in allowed:
        return {"action": "assign", "label": "指定经办人", "href": f"/tasks/{tid}#action", "primary": True}
    if "report" in allowed:
        if pending_reject:
            action = "submit_close" if fill_mode_for_event(pending_reject) == "close" else "report"
            return {"action": action, "label": "补充材料", "href": fill_href(tid, pending_reject), "primary": True}
        return {"action": "report", "label": "填报进度", "href": fill_href(tid, None), "primary": True}
    if "confirm_progress" in allowed:
        return {"action": "confirm_progress", "label": "确认进度", "href": f"/tasks/{tid}/review", "primary": True}
    if "approve_dept" in allowed:
        return {"action": "approve_dept", "label": "审核闭环", "href": f"/tasks/{tid}/review", "primary": True}
    if "approve_final" in allowed:
        return {"action": "approve_final", "label": "复核销号", "href": f"/tasks/{tid}/review", "primary": True}
    return {"action": "view", "label": "查看", "href": f"/tasks/{tid}", "primary": False}


def decorate_task(task: dict, helpers: list[dict], last_event: dict | None, user: dict,
                  today: date | None = None, pending_reject: dict | None = None) -> dict:
    t = dict(task)
    t.pop("type_reminder_json", None)
    t["helper_depts"] = helpers
    t["helper_dept_ids"] = [h["dept_id"] for h in helpers]
    t["helper_names"] = "、".join(h["name"] for h in helpers)
    t.update(deadline_info(task, today))
    t["stage_label"] = stage_name(task)
    allowed = allowed_actions(None, user, task)
    t["can_nudge"] = can_nudge(user, task)
    t["allowed_actions"] = allowed
    t["my_action"] = primary_action(user, task, allowed, pending_reject)
    t["last_event_action"] = last_event["action"] if last_event else None
    t["reject_pending"] = bool(pending_reject)
    t["latest_reject_note"] = (pending_reject.get("note") or "") if pending_reject else None
    t["is_overdue"] = t["display_status"] == "overdue_open" and task["stage"] not in TERMINAL_STAGES
    t["created_date"] = task["created_at"][:10]
    return t


def list_events(conn, task_id: int) -> list[dict]:
    rows = conn.execute(
        """SELECT e.*, p.period_label, u.name AS actor_name, u.position AS actor_position
           FROM events e JOIN users u ON u.userid = e.actor_id
           LEFT JOIN report_periods p ON p.event_id=e.id WHERE e.task_id = ? ORDER BY e.id ASC""",
        (task_id,),
    ).fetchall()
    events = []
    files_map: dict[int, list[dict]] = {}
    ids = [r["id"] for r in rows]
    if ids:
        ph = ",".join("?" * len(ids))
        frows = conn.execute(
            f"""SELECT ef.event_id, f.id AS file_id, f.name FROM event_files ef
                JOIN files f ON f.id = ef.file_id WHERE ef.event_id IN ({ph}) ORDER BY f.id""",
            ids,
        ).fetchall()
        for fr in frows:
            files_map.setdefault(fr["event_id"], []).append({"file_id": fr["file_id"], "name": fr["name"]})
    for r in rows:
        e = dict(r)
        e["action_label"] = ACTION_LABELS.get(e["action"], e["action"])
        if e["period_label"]:
            e["action_label"] += " · "+e["period_label"]
        e["files"] = files_map.get(e["id"], [])
        e["date_text"] = e["created_at"][5:16].replace("T", " ")
        events.append(e)
    return events


def get_task_detail(conn, user: dict, task_id: int, today: date | None = None) -> dict:
    task = get_task_row_or_404(conn, task_id)
    helpers = get_helper_depts(conn, task_id)
    helper_ids = [h["dept_id"] for h in helpers]
    if not can_view_task(conn, user, task, helper_ids):
        raise AppError(403, "FORBIDDEN", "你没有权限查看该事项")
    events = list_events(conn, task_id)
    last_event = events[-1] if events else None
    mode_event = _last_meaningful_events_map(conn,[task_id]).get(task_id)
    pending_reject = pending_reject_event(mode_event, task["stage"])
    t = decorate_task(task, helpers, last_event, user, today, pending_reject)
    prepare_nudges(conn, [t])
    base=task_type_to_dict(conn.execute("SELECT * FROM task_types WHERE id=?",(task["type_id"],)).fetchone())["reminder_json"]
    t["schedule"]=schedules.describe(reminder_rule(task),base,now_bj(),date.fromisoformat(task["due_on"]),task,conn)
    t["events"] = events
    t["work_change"] = rounds.current(conn,task_id)
    t["round_id"] = t["work_change"].get("event_id",0)
    current_events = [e for e in events if e["id"] > t["round_id"] and e["actor_id"] == task["assignee_id"]]
    t["previous_submission"] = next((e for e in reversed(events) if e["action"]=="submit_close"
                                     and e["id"] < t["round_id"]),None)
    t["reviewer_active"] = bool(task["reviewer_active"])
    # 最新进展（最近一次填报或闭环申请）
    latest_note = None
    for e in reversed(current_events):
        if e["action"] in ("report", "submit_close"):
            latest_note = {
                "note": e["note"], "actor_name": e["actor_name"], "created_at": e["created_at"],
                "action_label": e["action_label"], "time_text": e["created_at"][5:16].replace("T", " "),
            }
            break
    t["latest_note"] = latest_note
    # Keep prior requirements only in the event history.
    t["previous_reject"] = not pending_reject and any(
        e["action"]=="reject" and e["id"] < t["round_id"] for e in events)
    t["latest_reject"] = None
    if pending_reject:
        le = pending_reject
        t["latest_reject"] = {"note": le["note"], "actor_name": le["actor_name"],
                              "time_text": le["created_at"][5:16].replace("T", " "),
                              "from_stage": le.get("from_stage")}
    t["fill_mode"] = fill_mode_for_event(pending_reject)
    t["source_file"] = None
    if task.get("source_file_id"):
        f = conn.execute("SELECT id, name FROM files WHERE id = ?", (task["source_file_id"],)).fetchone()
        if f:
            t["source_file"] = {"file_id": f["id"], "name": f["name"]}
    assignees = []
    if "assign" in t["allowed_actions"] or "transfer" in t["allowed_actions"]:
        assignees = assignee_candidates(conn, task["owner_dept_id"],task["reviewer_id"])
    from . import signatures
    t["assignees"] = assignees
    t["route_choices"] = route_choices(conn,t["helper_dept_ids"]) if "route_dept" in t["allowed_actions"] else []
    t["signers"] = signatures.participants(conn,task_id)
    t["sign_options"] = []
    if {"approve_dept","approve_final"} & set(t["allowed_actions"]):
        previous = {r["userid"] for r in t["signers"]}
        t["sign_options"] = [r for uid,r in signatures.candidates(conn,task,user["userid"]).items() if uid not in previous]
    t["reviewer_candidates"] = (
        handover_candidates(conn, task)
        if "reassign_reviewer" in t["allowed_actions"] else []
    )
    # 更正表单可选的经办人（全部部门在职成员，前端按所选主办部门过滤）
    t["amend_assignees"] = []
    if "amend" in t["allowed_actions"] and task.get("assignee_id"):
        rows = conn.execute(
            """SELECT m.dept_id, d.name AS dept_name, u.userid, u.name, u.position, m.is_leader
               FROM memberships m JOIN users u ON u.userid = m.userid
               JOIN departments d ON d.dept_id = m.dept_id
               WHERE u.active = 1 AND d.active = 1 AND m.dept_id != ?
               ORDER BY d.sort, m.is_leader DESC, u.userid""",
            (ROOT_DEPT_ID,),
        ).fetchall()
        t["amend_assignees"] = [dict(r) for r in rows]
    last_submit = None
    for e in reversed(current_events):
        if e["action"] == "submit_close":
            last_submit = e["created_at"]
            break
    t["last_submit_close_at"] = last_submit
    if last_submit:
        t["assignee_submitted_on_time"] = iso_to_date(last_submit) <= date.fromisoformat(task["due_on"])
    else:
        t["assignee_submitted_on_time"] = None
    return t


def listing_filters_sql(filters: dict) -> tuple[list[str], list]:
    where: list[str] = []
    params: list = []
    if filters.get("stage"):
        where.append("t.stage = ?")
        params.append(filters["stage"])
    if filters.get("dept_id"):
        where.append("t.owner_dept_id = ?")
        params.append(int(filters["dept_id"]))
    if filters.get("type_id"):
        where.append("t.type_id = ?")
        params.append(int(filters["type_id"]))
    q = (filters.get("q") or "").strip()
    if q:
        where.append("(t.title LIKE ? OR t.code LIKE ? OR t.source LIKE ?)")
        params.extend([f"%{q}%"] * 3)
    return where, params


def _bind_named(sql_text: str, params: list, named: dict) -> str:
    """把位置参数占位符 ? 依次绑定为命名参数，便于与 :as_of 等命名参数混用。"""
    out = sql_text
    for p in params:
        key = f"p{len(named)}"
        named[key] = p
        out = out.replace("?", f":{key}", 1)
    return out


BUCKET_SQL = {
    "due": "t.stage != 'cancelled' AND t.due_on <= :as_of",
    "in_progress": "t.stage!='cancelled' AND NOT (t.stage='closed' AND substr(t.closed_at,1,10)<=:as_of)",
    "closed_all": "t.stage='closed' AND substr(t.closed_at,1,10)<=:as_of",
    "closed": "t.due_on <= :as_of AND t.stage = 'closed' AND substr(t.closed_at, 1, 10) <= :as_of",
    "on_time": ("t.due_on <= :as_of AND t.stage = 'closed' AND substr(t.closed_at, 1, 10) <= :as_of "
                "AND substr(t.closed_at, 1, 10) <= t.due_on"),
    "overdue_open": ("t.stage != 'cancelled' AND t.due_on < :as_of AND NOT (t.stage = 'closed' "
                     "AND substr(t.closed_at, 1, 10) <= :as_of)"),
    "late_closed": ("t.due_on <= :as_of AND t.stage = 'closed' AND substr(t.closed_at, 1, 10) <= :as_of "
                    "AND substr(t.closed_at, 1, 10) > t.due_on"),
    "open": ("t.stage != 'cancelled' AND NOT (t.stage = 'closed' AND substr(t.closed_at, 1, 10) <= :as_of) "
             "AND t.due_on >= :as_of"),
    "not_due": "t.stage != 'cancelled' AND t.due_on > :as_of",
    "overdue": "t.stage NOT IN ('closed', 'cancelled') AND t.due_on < :as_of",
}
BUCKET_LABELS = {
    "due": "已到期事项",
    "in_progress": "办理中事项",
    "closed_all": "已销号事项（含提前完成）",
    "closed": "已到期且已销号事项",
    "on_time": "按时闭环事项",
    "overdue_open": "超期推进中事项",
    "late_closed": "超期关闭事项",
    "open": "推进中事项（未到期）",
    "not_due": "尚未到期事项",
    "overdue": "当前超期未闭环事项（实时）",
}


_HISTORY_FIELDS = ("version", "title", "description", "type_id", "source", "occurred_on",
                   "due_on", "owner_dept_id", "reviewer_id", "assignee_id", "stage", "closed_at")


def snapshot_task(conn, task, now):
    """Preserve the state immediately before a change, in the same write transaction."""
    fields = ",".join(_HISTORY_FIELDS)
    marks = ",".join("?" for _ in _HISTORY_FIELDS)
    conn.execute(f"INSERT INTO task_history(task_id,changed_at,{fields}) VALUES(?,?,{marks})",
                 (task["id"],to_iso(now),*(task[k] for k in _HISTORY_FIELDS)))


def _as_of_tasks(cutoff):
    # The first edit after the end of the selected day holds the closing state of that day.
    fields = ", ".join(f"CASE WHEN h.task_id IS NULL THEN t.{k} ELSE h.{k} END AS {k}"
                       for k in _HISTORY_FIELDS)
    return f"""WITH dated_tasks AS (
        SELECT t.id,t.code,t.created_by,t.created_at,t.source_file_id,{fields}
        FROM tasks t LEFT JOIN task_history h ON h.task_id=t.id AND h.version=(
            SELECT MIN(v.version) FROM task_history v
            WHERE v.task_id=t.id AND substr(v.changed_at,1,10)>{cutoff})
    ) """


def list_tasks(conn, user: dict, *, mine: bool = False, stage: str | None = None,
               dept_id: int | None = None, type_id: int | None = None,
               bucket: str | None = None, as_of: str | date | None = None,
               q: str | None = None, page: int = 1, page_size: int = 20, annual: bool = False,
               today: date | None = None) -> dict:
    today = today or today_bj()
    page = max(1, int(page or 1))
    page_size = max(1, min(100, int(page_size or 20)))
    named: dict = {}
    where: list[str] = []
    vis_sql, vis_params = visibility_clause(conn, user)
    where.append(_bind_named(vis_sql, vis_params, named))
    if mine:
        rel_sql, rel_params = related_clause(conn, user)
        where.append(_bind_named(rel_sql, rel_params, named))
    if stage:
        where.append("t.stage = :stage")
        named["stage"] = stage
    if dept_id:
        where.append("t.owner_dept_id = :dept_id")
        named["dept_id"] = int(dept_id)
    if type_id:
        where.append("t.type_id = :type_id")
        named["type_id"] = int(type_id)
    q_clean = (q or "").strip()
    if q_clean:
        where.append("(t.title LIKE :q OR t.code LIKE :q OR t.source LIKE :q)")
        named["q"] = f"%{q_clean}%"
    if bucket:
        if bucket not in BUCKET_SQL:
            raise AppError(422, "VALIDATION_ERROR", f"未知的清单口径：{bucket}")
        as_of_date = as_of or today
        if isinstance(as_of_date, str):
            try:
                as_of_date = date.fromisoformat(as_of_date[:10])
            except ValueError:
                raise AppError(422, "VALIDATION_ERROR", "as_of 日期格式应为 YYYY-MM-DD")
        where.append(BUCKET_SQL[bucket])
        if bucket != "overdue":
            if annual:
                where.append("t.occurred_on >= :year_start")
                named["year_start"] = as_of_date.replace(month=1, day=1).isoformat()
            where.append("t.occurred_on <= :as_of")
            # 统计清单按主办部门归属，普通台账仍展示有权查看的协办事项。
            scope = stats_scope_depts(conn, user)
            if scope:
                slots = ",".join("?" * len(scope))
                where.append(_bind_named(f"t.owner_dept_id IN ({slots})", scope, named))
        named["as_of"] = as_of_date.isoformat()
    where_sql = " WHERE " + " AND ".join(where)
    historical = bool(bucket and bucket != "overdue")
    prefix = _as_of_tasks(":as_of") if historical else ""
    source = "dated_tasks" if historical else "tasks"
    total = conn.execute(prefix + f"SELECT COUNT(*) AS c FROM {source} t{where_sql}", named).fetchone()["c"]
    rows = conn.execute(
        prefix + _TASK_SELECT.replace("FROM tasks t", f"FROM {source} t") + where_sql +
        " ORDER BY CASE WHEN t.stage IN ('closed', 'cancelled') THEN 1 ELSE 0 END, t.due_on ASC, t.id ASC LIMIT :limit OFFSET :offset",
        {**named, "limit": page_size, "offset": (page - 1) * page_size},
    ).fetchall()
    tasks = [dict(r) for r in rows]
    ids = [t["id"] for t in tasks]
    past = historical and as_of_date < today
    helpers = {} if past else _helpers_map(conn, ids)
    last_events = {} if past else _last_events_map(conn, ids)
    mode_events = {} if past else _last_meaningful_events_map(conn, ids)
    if historical:
        today = as_of_date
    items = [
        decorate_task(t, helpers.get(t["id"], []), last_events.get(t["id"]), user, today,
                      pending_reject_event(mode_events.get(t["id"]), t["stage"]))
        for t in tasks
    ]
    if not past:
        prepare_nudges(conn, items)
    if past:
        for item in items:
            item["allowed_actions"] = []
            item["my_action"] = primary_action(user,item,[])
    return {"items": items, "total": total, "page": page, "page_size": page_size}


# ---------------------------------------------------------------------------
# 写操作：建单、动作流转
# ---------------------------------------------------------------------------

def _clean_text(value, field: str, *, required: bool = True, max_len: int = 2000) -> str:
    text = "" if value is None else str(value).strip()
    if required and not text:
        raise AppError(422, "VALIDATION_ERROR", f"「{field}」不能为空")
    if len(text) > max_len:
        raise AppError(422, "VALIDATION_ERROR", f"「{field}」不能超过 {max_len} 字")
    return text


def _parse_date_field(value, field: str) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    text = ("" if value is None else str(value)).strip()
    if not text:
        raise AppError(422, "VALIDATION_ERROR", f"「{field}」不能为空")
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        raise AppError(422, "VALIDATION_ERROR", f"「{field}」日期格式应为 YYYY-MM-DD")


def _next_task_code(conn, day: date) -> str:
    year = day.year
    prefix = f"DB-{year}-"
    row = conn.execute("SELECT code AS m FROM tasks WHERE code LIKE ? ORDER BY length(code) DESC, code DESC LIMIT 1", (prefix + "%",)).fetchone()
    seq = 0
    if row and row["m"]:
        try:
            seq = int(str(row["m"]).rsplit("-", 1)[1])
        except (ValueError, IndexError):
            seq = 0
    return f"{prefix}{seq + 1:04d}"


def _insert_event(conn, task_id: int, action: str, actor_id: str, note: str,
                  from_stage: str | None, to_stage: str | None, now: datetime) -> int:
    cur = conn.execute(
        """INSERT INTO events (task_id, action, actor_id, note, from_stage, to_stage, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id""",
        (task_id, action, actor_id, note, from_stage, to_stage, to_iso(now)),
    )
    return int(cur.fetchone()["id"])


def enqueue_notification(conn, *, task_id: int | None, recipient_id: str, kind: str, content: str,
                         link: str, dedup_key: str, now: datetime) -> bool:
    """写入待发消息；接收人不存在/已停用时跳过。返回是否新增。"""
    if isinstance(conn, db.Rehearsal) or not config.pilot_allowed(recipient_id):
        return False
    u = conn.execute("SELECT active FROM users WHERE userid = ?", (recipient_id,)).fetchone()
    if not u or not u["active"]:
        return False
    cur = conn.execute(
        """INSERT OR IGNORE INTO notifications
           (task_id, recipient_id, kind, content, link, dedup_key, status, created_at)
           VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)""",
        (task_id, recipient_id, kind, content, link, dedup_key, to_iso(now)),
    )
    return cur.rowcount > 0


def _msg(task: dict, line: str, link: str) -> str:
    """统一消息模板：标题、说明、截止/部门、按动作落地的跳转链接。"""
    return (
        f"【经营闭环】{task['code']}《{task['title']}》\n"
        f"{line}\n"
        f"截止 {task['due_on']} · 主办：{task.get('owner_dept_name', '')}\n"
        f"{link}"
    )


def notify_helpers(conn,tid,recipients,eid,now):
    task = _fetch_task_row(conn,tid)
    for uid in sorted(set(recipients)-{task["reviewer_id"]}):
        link = config.BASE_URL + f"/tasks/{tid}"
        enqueue_notification(conn,task_id=tid,recipient_id=uid,kind="helper_notice",
            content=_msg(task,"【协办知会】仅供知悉，无需办理或回复。",link),
            link=link,dedup_key=f"evt:{eid}:helper_notice:{uid}",now=now)


def feedback_line(action, actor_name, note, from_stage):
    if action == "confirm_progress":
        return f"{actor_name} 已确认进度，请继续推进。"
    excerpt = (note or "").strip()
    if len(excerpt) > 80:
        excerpt = excerpt[:80] + "…"
    if excerpt and excerpt[-1] not in "。！？.!?…":
        excerpt += "。"
    if from_stage in CLOSE_REJECT_STAGES:
        return f"闭环材料被退回：{excerpt}请补充后重新提交。"
    return f"填报进度被退回：{excerpt}请补充后重新填报。"


def _notify_for_event(conn, task_id: int, event_id: int, action: str, actor_name: str,
                      now: datetime, note: str = "", new_assignee: str | None = None,
                      assignee_changed: bool = False) -> None:
    task = _fetch_task_row(conn, task_id)
    last_event = _last_events_map(conn, [task_id]).get(task_id)
    admin_ids = final_reviewers(conn,task)

    def send(recipient: str, kind: str, line: str, suffix: str = "") -> None:
        if not recipient:
            return
        link = notification_link(conn, task, recipient, kind, last_event)
        dedup = f"evt:{event_id}:{kind}:{recipient}{suffix}"
        enqueue_notification(conn, task_id=task_id, recipient_id=recipient, kind=kind,
                             content=_msg(task, line, link), link=link, dedup_key=dedup, now=now)

    if action == "route_dept":
        send(task["reviewer_id"], "assign_todo", "数智化工作组已指定贵部门办理，请指定经办人。")
    elif action == "create":
        send(task["reviewer_id"], "assign_todo", "数智化工作组新事项，请综合办公室指定经办部门。" if waiting_department(task) else "新事项已派发，请指定经办人。")
        notified = {task["reviewer_id"]}
        for hid in get_helper_dept_ids(conn, task_id):
            for member in helper_recipients(conn, hid):
                uid = member["userid"]
                if uid not in notified:
                    send(uid, "helper_notice", "【协办知会】仅供知悉，无需办理或回复。")
                    notified.add(uid)
    elif action == "assign":
        send(task["assignee_id"], "assigned", "已指派您为经办人，请按期填报进度。")
    elif action == "transfer":
        send(task["assignee_id"], "assigned", f"事项经办人已调整为 {new_assignee}，请按期填报进度。")
    elif action == "report":
        send(task["reviewer_id"], "progress_todo", f"{actor_name} 已填报工作进度，请确认。")
    elif action in ("confirm_progress","reject"):
        kind = "progress_confirmed" if action=="confirm_progress" else "rejected"
        send(task["assignee_id"],kind,feedback_line(action,actor_name,note,(last_event or {}).get("from_stage")))
    elif action == "submit_close":
        send(task["reviewer_id"], "dept_review_todo", f"{actor_name} 已提交闭环申请及证明附件，请审核。")
    elif action == "approve_dept":
        for aid in admin_ids:
            send(aid, "final_review_todo", f"{actor_name} 已完成部门审核，请复核销号。")
    elif action == "approve_final":
        send(task["assignee_id"], "closed_notice", "已复核通过并正式销号。")
        send(task["reviewer_id"], "closed_notice", "已复核通过并正式销号。")
    elif action == "reassign_reviewer":
        if task["sign_pending"]:
            return
        if task["stage"]=="final_review":
            # An incoming reviewer is not the person who approved this submission.
            # Only invite eligible final reviewers who lack a notice for this round.
            approval = conn.execute("""SELECT MAX(id) AS eid FROM events
                WHERE task_id=? AND action='approve_dept'""",(task_id,)).fetchone()["eid"]
            for uid in admin_ids:
                if not approval or not task["assignee_active"]:
                    continue
                key = f"evt:{approval}:final_review_todo:{uid}"
                if conn.execute("""SELECT 1 FROM notifications WHERE task_id=? AND recipient_id=?
                        AND (dedup_key=? OR dedup_key=?) AND status IN ('sent','pending','failed')""",
                        (task_id,uid,key,key+":handover")).fetchone():
                    continue
                link = notification_link(conn,task,uid,"final_review_todo")
                enqueue_notification(conn,task_id=task_id,recipient_id=uid,kind="final_review_todo",
                    content=_msg(task,"部门审核已完成，请复核销号。",link),link=link,
                    dedup_key=key+":handover",now=now)
            return
        send(task["reviewer_id"], "reviewer_reassigned", "您已被指定为该事项审核人，请按当前阶段办理。")
    elif action == "amend":
        send(task["reviewer_id"], "task_amended", "事项信息已更正，请按最新内容办理。")
        if new_assignee or assignee_changed:
            line = ("您已被调整为经办人，事项信息已更正，请按最新内容办理。" if assignee_changed
                    else "事项信息已更正，请按最新内容办理。")
            send(task["assignee_id"], "task_amended", line)
    elif action == "cancel":
        send(task["assignee_id"], "task_cancelled", "该事项已作废，无需继续办理。")
        send(task["reviewer_id"], "task_cancelled", "该事项已作废，无需继续办理。")


MAX_BATCH_TASKS = 50


def create_task(conn, actor_id: str, data: dict, now: datetime | None = None,
                notify: bool = True, request_id=None) -> dict:
    item = {k: v for k, v in data.items() if k != "request_id"}
    return _dispatch(conn, actor_id, [item], now, notify, request_id or data.get("request_id"), single=True)


def create_tasks_batch(conn, actor_id: str, items, now: datetime | None = None,
                       notify: bool = True, request_id=None) -> dict:
    return _dispatch(conn, actor_id, items, now, notify, request_id, single=False)


def _dispatch(conn, actor_id, items, now, notify, request_id, *, single):
    if config.MDM_PILOTS is not None and not config.MDM_LIVE and not isinstance(conn, db.Rehearsal):
        raise AppError(409, "TRIAL_ONLY", "两人试用期间仅支持隔离试跑，未正式派发")
    now = now or now_bj()
    if request_id is not None and (not isinstance(request_id,str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", request_id)):
        raise AppError(422, "VALIDATION_ERROR", "派发批次号不正确")
    with db.tx(conn):
        actor = user_context(conn, actor_id)
        if not actor:
            raise AppError(401, "UNAUTHENTICATED", "请先登录")
        if not actor["can_create"]:
            raise AppError(403, "FORBIDDEN", "仅战略经营部可建单派发")
        if not isinstance(items, (list, tuple)) or not items:
            raise AppError(422, "VALIDATION_ERROR", "请至少保留一条要派发的事项")
        if len(items) > MAX_BATCH_TASKS:
            raise AppError(422, "VALIDATION_ERROR", f"单次最多批量派发 {MAX_BATCH_TASKS} 条事项")
        if request_id:
            digest = hashlib.sha256(json.dumps([single,items],sort_keys=True,default=str).encode()).hexdigest()
            old = conn.execute("SELECT digest,result_json FROM dispatch_receipts WHERE userid=? AND request_id=?",
                               (actor_id,request_id)).fetchone()
            if old:
                if old["digest"] != digest:
                    raise AppError(409, "BATCH_CONFLICT", "这个批次已经派发，内容与本次不同，请核对派发记录")
                return json.loads(old["result_json"])
        prepared = []
        for idx, item in enumerate(items, 1):
            if not isinstance(item, dict):
                raise AppError(422, "VALIDATION_ERROR", f"第 {idx} 条：数据格式不正确")
            try:
                prepared.append(_prepare_new_task(conn, item, actor))
            except AppError as exc:
                if single:
                    raise
                raise AppError(exc.status_code, exc.code, f"第 {idx} 条：{exc.message}",
                               {**exc.extra,"item_index":idx-1}) from exc
        created = [_insert_new_task(conn, actor_id, actor["name"], v, now, notify) for v in prepared]
        result = created[0] if single else {"items": created, "count": len(created)}
        if request_id:
            conn.execute("INSERT INTO dispatch_receipts(userid,request_id,digest,result_json) VALUES(?,?,?,?)",
                         (actor_id,request_id,digest,json.dumps(result,ensure_ascii=False)))
            if not single:
                from . import drafts
                drafts.finish_batch(conn,actor_id,request_id,result)
        return result


def _prepare_new_task(conn, data: dict, actor: dict) -> dict:
    """校验建单字段并解析审核人，返回入库所需的规范值（不写库）。"""
    title = _clean_text(data.get("title"), "事项标题", max_len=120)
    description = _clean_text(data.get("description"), "事项描述", required=False, max_len=2000)
    source = _clean_text(data.get("source"), "事项来源/依据", max_len=200)
    occurred_on = _parse_date_field(data.get("occurred_on"), "事项产生时间")
    due_on = _parse_date_field(data.get("due_on"), "截止日期")
    if due_on < occurred_on:
        raise AppError(422, "VALIDATION_ERROR", "截止日期不能早于事项产生时间")

    try:
        type_id = int(data.get("type_id"))
    except (TypeError, ValueError):
        raise AppError(422, "VALIDATION_ERROR", "请选择事项类型")
    ttype = conn.execute("SELECT * FROM task_types WHERE id = ?", (type_id,)).fetchone()
    if not ttype or not ttype["active"]:
        raise AppError(422, "VALIDATION_ERROR", "事项类型不存在或已停用")

    source_file_id = data.get("source_file_id")
    if source_file_id not in (None, ""):
        try:
            source_file_id = int(source_file_id)
        except (TypeError, ValueError):
            raise AppError(422, "VALIDATION_ERROR", "来源纪要文件无效")
        f = conn.execute("SELECT * FROM files WHERE id = ?", (source_file_id,)).fetchone()
        if not f or f["purpose"] != "minutes" or not _can_access_file(conn, actor, dict(f)):
            raise AppError(422, "VALIDATION_ERROR", "来源纪要文件无效")
    else:
        source_file_id = None

    try:
        owner_dept_id = int(data.get("owner_dept_id"))
    except (TypeError, ValueError):
        raise AppError(422, "VALIDATION_ERROR", "请选择主办部门")
    group = owner_dept_id == DIGITAL_GROUP_ID
    if group:
        owner_dept_id = group_office(dept_options(conn))
        if not owner_dept_id:
            raise AppError(422,"NO_OFFICE","未匹配到唯一的综合办公室，请核对组织名册")
    owner = conn.execute("SELECT * FROM departments WHERE dept_id = ? AND active = 1", (owner_dept_id,)).fetchone()
    if not owner or owner_dept_id == ROOT_DEPT_ID:
        raise AppError(422, "VALIDATION_ERROR", "主办部门不存在或不可选")

    helper_ids = _parse_helper_ids(conn, data.get("helper_dept_ids") or [], owner_dept_id)

    reviewer = resolve_reviewer(conn, owner_dept_id)
    if not reviewer:
        raise AppError(
            422, "REVIEWER_UNRESOLVED",
            f"主办部门「{owner['name']}」未设置唯一的部门负责人，无法派发",
        )

    if group:
        ctx = user_context(conn,reviewer["userid"])
        if not ctx or (ctx["is_exec"] and not ctx["is_admin"]):
            raise AppError(422,"NO_OFFICE","综合办公室负责人当前无法办理")
        if not route_choices(conn,helper_ids):
            raise AppError(422,"NO_ROUTE","暂无可指定的经办部门，请核对企微可见范围和责任人员")
    elif not assignee_candidates(conn, owner_dept_id, reviewer["userid"]):
        raise AppError(422, "NO_ASSIGNEE", f"主办部门「{owner['name']}」暂无可指定经办人，请先补充人员或更换部门")
    unresolved = data.get("unmatched_helpers") or []
    if not isinstance(unresolved,list) or len(unresolved)>50 or any(
            not isinstance(n,str) or not n.strip() or len(n)>120 for n in unresolved):
        raise AppError(422, "VALIDATION_ERROR", "请核对协办部门名称")
    from . import minutes
    analysis = minutes.helper_analysis(conn,description)
    unresolved = list(dict.fromkeys(unresolved + analysis["unmatched_helpers"]))
    matched = analysis["matched_helpers"]
    compare = analysis["helper_explicit"] or data.get("had_helper_text") is True
    # An unmatched name can be mapped manually alongside the known departments.
    # The existing explicit unknown-name check below covers such additional choices.
    if analysis["unmatched_helpers"]:
        mismatch = not set(matched).issubset(helper_ids)
    else:
        mismatch = compare and set(matched) != set(helper_ids)
    resolution = data.get("helper_resolution") or {}
    # An explicit override applies only to the exact text and both department lists reviewed.
    valid = (isinstance(resolution,dict) and resolution.get("choice") in ("keep","description")
             and resolution.get("description") == description
             and resolution.get("selected_ids") == helper_ids and resolution.get("matched_ids") == matched
             and (resolution["choice"] == "keep" or not mismatch))
    if (mismatch or resolution) and not valid:
        raise AppError(422, "HELPER_MISMATCH", "描述与所选协办部门不一致，请核对知会范围",
                       {"field":"helperConflict","matched_helpers":matched,"unmatched_helpers":unresolved})

    def department_names(ids):
        return "、".join(conn.execute("SELECT name FROM departments WHERE dept_id=?", (hid,)).fetchone()["name"]
                         for hid in ids) or "无"

    helper_note = ""
    if valid:
        choice = "保留当前选择" if resolution["choice"] == "keep" else "按描述更新"
        helper_note = f"。协办核对（{choice}），描述识别「{department_names(matched)}」，实际知会「{department_names(helper_ids)}」"
    if unresolved:
        decision = data.get("helper_decision")
        if decision != ("selected" if helper_ids else "skip"):
            raise AppError(422, "HELPER_UNRESOLVED", "请核对未匹配的协办部门，选择知会部门或明确无需知会",
                           {"field":"resolved","unmatched_helpers":unresolved})
        helper_note += "。原文协办待匹配（" + "、".join(unresolved) + "），人工核对后" + (
            "知会" + department_names(helper_ids) if helper_ids else "本条无需知会")
    return {
        "schedule":schedules.effective(reminder_rule(dict(ttype)),data.get("frequency")),
        "schedule_source":"本事项自定义" if data.get("frequency") is not None else "派发时默认",
        "helper_note": helper_note,
        "title": title, "description": description, "source": source,
        "occurred_on": occurred_on, "due_on": due_on, "type_id": type_id,
        "source_file_id": source_file_id, "owner_dept_id": owner_dept_id,
        "group": group, "owner_name": owner["name"], "helper_ids": helper_ids, "reviewer": reviewer,
    }


def _insert_new_task(conn, actor_id: str, actor_name: str, v: dict, now: datetime,
                     notify: bool = True) -> dict:
    """在当前事务内插入一条新事项、协办部门、建单事件与通知。"""
    code = _next_task_code(conn, now.date())
    cur = conn.execute(
        """INSERT INTO tasks (code, title, description, type_id, source, source_file_id,
                              occurred_on, due_on, owner_dept_id, reviewer_id, assignee_id,
                              stage, created_by, created_at, closed_at, version)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'pending_assign', ?, ?, NULL, 1) RETURNING id""",
        (code, v["title"], v["description"], v["type_id"], v["source"], v["source_file_id"],
         v["occurred_on"].isoformat(), v["due_on"].isoformat(), v["owner_dept_id"],
         v["reviewer"]["userid"], actor_id, to_iso(now)),
    )
    task_id = int(cur.fetchone()["id"])
    if v.get("group"):
        conn.execute("INSERT INTO digital_routes(task_id,office_id) VALUES (?,?)",(task_id,v["owner_dept_id"]))
    schedules.freeze(conn,task_id,v["schedule"],v["schedule_source"],now)
    for hid in v["helper_ids"]:
        conn.execute("INSERT INTO task_helpers (task_id, dept_id) VALUES (?, ?)", (task_id, hid))
    ev_note = f"建单并派发至{v['owner_name']}，审核人：{v['reviewer']['name']}"
    if v.get("group"):
        ev_note = "数智化工作组 · 综合办公室承接，待指定经办部门。" + ev_note
    ev_note += v["helper_note"]
    event_id = _insert_event(conn, task_id, "create", actor_id, ev_note, None, "pending_assign", now)
    if notify:
        _notify_for_event(conn, task_id, event_id, "create", actor_name, now)
    return {
        "id": task_id, "code": code, "title": v["title"], "stage": "pending_assign",
        "owner_dept_id": v["owner_dept_id"], "owner_dept_name": v["owner_name"],
        "reviewer_id": v["reviewer"]["userid"], "reviewer_name": v["reviewer"]["name"],
        "version": 1, "created_at": to_iso(now),
    }


def _validate_proof_files(conn, task_id: int, actor_id: str, file_ids) -> list[int]:
    if not isinstance(file_ids, (list, tuple)) or not file_ids:
        raise AppError(422, "VALIDATION_ERROR", "申请闭环必须上传至少一份证明附件")
    out: list[int] = []
    start = rounds.boundary(conn,task_id)
    for fid in file_ids:
        try:
            fid = int(fid)
        except (TypeError, ValueError):
            raise AppError(422, "VALIDATION_ERROR", "证明附件参数不正确")
        if fid in out:
            continue
        f = conn.execute("SELECT * FROM files WHERE id = ?", (fid,)).fetchone()
        if not f or f["purpose"] != "proof":
            raise AppError(422, "INVALID_ATTACHMENT", "证明附件无效")
        if f["task_id"] != task_id or f["uploader_id"] != actor_id:
            raise AppError(422, "INVALID_ATTACHMENT", "证明附件不属于本次事项或非本人上传")
        proof = conn.execute("SELECT event_id FROM proof_rounds WHERE file_id=?",(fid,)).fetchone()
        if (proof["event_id"] if proof else 0) != start:
            raise AppError(409,"PROOF_CHANGED","证明属于变更前的事项，请按当前要求重新上传")
        used = conn.execute("SELECT 1 FROM event_files WHERE file_id = ? LIMIT 1", (fid,)).fetchone()
        if used:
            raise AppError(422, "INVALID_ATTACHMENT", "该附件已用于其他提交，请重新上传")
        out.append(fid)
    return out


def _active_dept_member(conn, userid: str, dept_id: int) -> dict:
    """改派目标：在职，且为主办部门成员、该部门负责人或该部门指定审核人。"""
    target = get_user(conn, userid)
    if not target or not target["active"]:
        raise AppError(422, "VALIDATION_ERROR", "审核人不存在或已停用")
    member = conn.execute("SELECT 1 FROM memberships WHERE userid = ? AND dept_id = ?",
                          (userid, dept_id)).fetchone()
    designated = conn.execute(
        "SELECT 1 FROM roles WHERE userid = ? AND role = 'reviewer' AND scope_dept_id = ?",
        (userid, dept_id),
    ).fetchone()
    if not member and not designated:
        raise AppError(422, "VALIDATION_ERROR", "审核人须为主办部门在职成员或该部门指定审核人")
    return target


def _parse_helper_ids(conn, helper_raw, owner_dept_id: int) -> list[int]:
    if helper_raw is None:
        return []
    if not isinstance(helper_raw, (list, tuple)):
        raise AppError(422, "VALIDATION_ERROR", "协办部门格式不正确")
    helper_ids: list[int] = []
    for h in helper_raw:
        try:
            hid = int(h)
        except (TypeError, ValueError):
            raise AppError(422, "VALIDATION_ERROR", "协办部门格式不正确")
        if hid not in helper_ids:
            helper_ids.append(hid)
    for hid in helper_ids:
        if hid == owner_dept_id:
            raise AppError(422, "VALIDATION_ERROR", "协办部门不能与主办部门相同")
        hd = conn.execute("SELECT * FROM departments WHERE dept_id = ? AND active = 1", (hid,)).fetchone()
        if not hd or hid == ROOT_DEPT_ID:
            raise AppError(422, "VALIDATION_ERROR", "协办部门不存在或不可选")
        if not helper_recipients(conn,hid):
            raise AppError(422,"HELPER_UNRESOLVED",f"协办部门「{hd['name']}」未配置可知会的负责人")
    return helper_ids


def _replace_helpers(conn, task_id: int, helper_ids: list[int]) -> None:
    conn.execute("DELETE FROM task_helpers WHERE task_id = ?", (task_id,))
    for hid in helper_ids:
        conn.execute("INSERT INTO task_helpers (task_id, dept_id) VALUES (?, ?)", (task_id, hid))


def apply_action(conn, task_id: int, actor_id: str, *, action: str, version,
                 note: str | None = None, assignee_id: str | None = None,
                 file_ids=None, reviewer_id: str | None = None, payload: dict | None = None,
                 now: datetime | None = None, notify: bool = True) -> dict:
    """执行事项动作：校验身份、阶段、version、字段与附件归属后原子更新。"""
    now = now or now_bj()
    payload = payload or {}
    if reviewer_id is None:
        reviewer_id = payload.get("reviewer_id")
    actor = user_context(conn, actor_id)
    if not actor:
        raise AppError(401, "UNAUTHENTICATED", "请先登录")
    if action not in ACTION_LABELS or action in ("create",):
        raise AppError(422, "VALIDATION_ERROR", f"未知操作：{action}")
    if isinstance(version, bool) or not isinstance(version, int):
        raise AppError(422, "VALIDATION_ERROR", "version 必须为整数")

    with db.tx(conn):
        task = _fetch_task_row(conn, task_id)
        if not task:
            raise AppError(404, "TASK_NOT_FOUND", "事项不存在")
        stage = task["stage"]

        from . import signatures
        actor = user_context(conn,actor_id)
        if not actor:
            raise AppError(403,"FORBIDDEN","当前成员已停用")
        if action == "end_unavailable_sign":
            return signatures.end_unavailable(conn,task,actor,version,note,now,notify)
        if action in (*signatures.REQUESTS, "sign"):
            return signatures.act(conn,task,actor,action,version,payload,note,now,notify)
        is_signer = task_id in actor["sign_task_ids"]
        if action == "reject" and task.get("sign_pending") and not is_signer and not actor["is_admin"] and actor_id != task["reviewer_id"]:
            raise AppError(403,"FORBIDDEN","请由当前签批人处理")
        if stage == "final_review" and action in ("approve_final","reject") and not independent(task,actor_id):
            raise AppError(403,"FORBIDDEN","复核人与经办人、部门审核人必须分开")
        # 1) 人员范围（先判身份，避免向无关人员泄露阶段信息）
        if not _actor_role_ok(actor, task, action):
            raise AppError(403, "FORBIDDEN", ROLE_FORBIDDEN_MSG[action])

        # 2) 阶段
        stage_ok = {
            "route_dept": waiting_department(task),
            "assign": stage == "pending_assign" and not waiting_department(task),
            "report": stage == "working",
            "confirm_progress": stage == "progress_review",
            "submit_close": stage == "working",
            "approve_dept": stage == "dept_review",
            "approve_final": stage == "final_review",
            "reject": stage in ("progress_review", "dept_review", "final_review"),
            "transfer": stage not in TERMINAL_STAGES and can_transfer_task(task),
            "reassign_reviewer": stage not in TERMINAL_STAGES,
            "amend": stage not in TERMINAL_STAGES,
            "cancel": stage not in TERMINAL_STAGES,
        }[action]
        if not stage_ok:
            if action == "transfer":
                raise AppError(409, "STAGE_CONFLICT", "该事项当前不满足转交条件（仅未销号且经办人已停用时可转交）")
            raise AppError(409, "STAGE_CONFLICT",
                           f"当前阶段「{STAGE_LABELS[stage]}」不能执行「{ACTION_LABELS[action]}」")

        if action in ("approve_dept","approve_final") and task["sign_pending"]:
            raise AppError(409,"SIGN_PENDING","尚有签批未完成")
        if action == "approve_dept" and not final_reviewers(conn,task):
            raise AppError(409,"NO_FINAL_REVIEWER","没有可独立复核的在职管理员，请先补充复核人")
        # reject 在待审阶段的精确审核人校验
        if action == "reject" and not is_signer:
            if stage in ("progress_review", "dept_review") and task["reviewer_id"] != actor_id:
                raise AppError(403, "FORBIDDEN", "仅当前环节审核人可退回")
            if stage == "final_review" and not actor["is_admin"]:
                raise AppError(403, "FORBIDDEN", "仅战略经营部可复核退回")

        # 3) version
        if task["version"] != version:
            raise AppError(409, "VERSION_CONFLICT", "事项已更新，请刷新后重试")

        if action in ("report","submit_close") and "round_id" in payload and (
                payload["round_id"] != rounds.boundary(conn,task_id)):
            raise AppError(409,"WORK_CHANGED","办理内容已变更，请重新核对材料")

        # 4) 字段与附件归属
        new_stage = stage
        updates: dict = {}
        ev_note = ""
        link_files: list[int] = []
        new_assignee_name = None
        if action == "route_dept":
            did = payload.get("handling_dept_id")
            if type(did) is not int or assignee_id or reviewer_id:
                raise AppError(422,"INVALID_ROUTE","本环节只需选择经办部门")
            target = next((d for d in route_choices(conn,get_helper_dept_ids(conn,task_id))
                           if d["dept_id"] == did),None)
            if not target:
                raise AppError(422,"INVALID_ROUTE","请选非协办、具备负责人和可指派人员的经办部门")
            updates.update(owner_dept_id=did,reviewer_id=target["reviewer"])
            ev_note = f"综合办公室指定{target['name']}办理，待{target['reviewer_name']}指定经办人"
        elif action == "assign":
            if not assignee_id or not isinstance(assignee_id, str):
                raise AppError(422, "VALIDATION_ERROR", "请选择经办人")
            target = get_user(conn, assignee_id)
            if not target or not target["active"]:
                raise AppError(422, "VALIDATION_ERROR", "经办人不存在或已停用")
            ok = conn.execute("SELECT 1 FROM memberships WHERE userid = ? AND dept_id = ?",
                              (assignee_id, task["owner_dept_id"])).fetchone()
            if not ok:
                raise AppError(422, "VALIDATION_ERROR", "经办人须为主办部门在职成员")
            if config.MDM_LIVE and assignee_id not in {r["userid"] for r in assignee_candidates(
                    conn,task["owner_dept_id"],task["reviewer_id"])}:
                raise AppError(422,"NO_ASSIGNEE","请指定可办理且有独立复核人的本部门经办人")
            new_stage = "working"
            updates["assignee_id"] = assignee_id
            ev_note = f"指派 {target['name']} 为经办人"
            new_assignee_name = target["name"]
        elif action == "report":
            ev_note = _clean_text(note, "进度说明", max_len=2000)
            new_stage = "progress_review"
        elif action == "confirm_progress":
            ev_note = _clean_text(note, "确认意见", required=False, max_len=1000)
            new_stage = "working"
        elif action == "submit_close":
            ev_note = _clean_text(note, "完成说明", max_len=2000)
            link_files = _validate_proof_files(conn, task_id, actor_id, file_ids)
            new_stage = "dept_review"
        elif action == "approve_dept":
            ev_note = _clean_text(note, "审核意见", required=False, max_len=1000)
            new_stage = "final_review"
        elif action == "approve_final":
            ev_note = _clean_text(note, "复核意见", required=False, max_len=1000)
            new_stage = "closed"
            updates["closed_at"] = to_iso(now)
        elif action == "reject":
            ev_note = _clean_text(note, "退回原因", max_len=1000)
            if task["sign_pending"]:
                ev_note = "本轮签批终止，" + ev_note
            new_stage = "working"
        elif action == "transfer":
            if not assignee_id or not isinstance(assignee_id, str):
                raise AppError(422, "VALIDATION_ERROR", "请选择接收的经办人")
            target = get_user(conn, assignee_id)
            if not target or not target["active"]:
                raise AppError(422, "VALIDATION_ERROR", "经办人不存在或已停用")
            ok = conn.execute("SELECT 1 FROM memberships WHERE userid = ? AND dept_id = ?",
                              (assignee_id, task["owner_dept_id"])).fetchone()
            if not ok:
                raise AppError(422, "VALIDATION_ERROR", "接收人须为主办部门在职成员")
            old_name = task.get("assignee_name") or task["assignee_id"]
            updates["assignee_id"] = assignee_id
            ev_note = f"由 {old_name} 转交至 {target['name']}"
            if stage != "working":
                new_stage = "working"
                ev_note += "，原审核终止，接收人须重新提交并审核"
            new_assignee_name = target["name"]
        elif action == "reassign_reviewer":
            if not reviewer_id or not isinstance(reviewer_id, str):
                raise AppError(422, "VALIDATION_ERROR", "请选择审核人")
            target = _active_dept_member(conn, reviewer_id, task["owner_dept_id"])
            if reviewer_id == task["reviewer_id"]:
                raise AppError(422, "VALIDATION_ERROR", "新审核人与当前审核人相同")
            old_name = task.get("reviewer_name") or task["reviewer_id"]
            updates["reviewer_id"] = reviewer_id
            ev_note = f"审核人由 {old_name} 改派为 {target['name']}"
            new_assignee_name = None
        elif action == "amend":
            changes: list[str] = []
            if "title" in payload:
                new_title = _clean_text(payload.get("title"), "事项标题", max_len=120)
                if new_title != task["title"]:
                    updates["title"] = new_title
                    changes.append(f"标题由「{task['title']}」改为「{new_title}」")
            if "description" in payload:
                new_desc = _clean_text(payload.get("description"), "事项描述", required=False, max_len=2000)
                if new_desc != (task["description"] or ""):
                    updates["description"] = new_desc
                    changes.append(f"描述由「{task['description'] or ''}」改为「{new_desc}」")
            if "source" in payload:
                new_source = _clean_text(payload.get("source"), "事项来源/依据", max_len=200)
                if new_source != (task["source"] or ""):
                    updates["source"] = new_source
                    changes.append("来源")
            occurred_on = task["occurred_on"]
            due_on = task["due_on"]
            if "occurred_on" in payload:
                occurred_on = _parse_date_field(payload.get("occurred_on"), "事项产生时间").isoformat()
                if occurred_on != task["occurred_on"]:
                    updates["occurred_on"] = occurred_on
                    changes.append("产生时间")
            if "due_on" in payload:
                due_on = _parse_date_field(payload.get("due_on"), "截止日期").isoformat()
                if due_on != task["due_on"]:
                    updates["due_on"] = due_on
                    changes.append(f"截止日期由 {task['due_on']} 改为 {due_on}")
            if due_on < occurred_on:
                raise AppError(422, "VALIDATION_ERROR", "截止日期不能早于事项产生时间")
            if "type_id" in payload:
                try:
                    type_id = int(payload.get("type_id"))
                except (TypeError, ValueError):
                    raise AppError(422, "VALIDATION_ERROR", "请选择事项类型")
                ttype = conn.execute("SELECT * FROM task_types WHERE id = ?", (type_id,)).fetchone()
                if not ttype or not ttype["active"]:
                    raise AppError(422, "VALIDATION_ERROR", "事项类型不存在或已停用")
                if type_id != task["type_id"]:
                    updates["type_id"] = type_id
                    changes.append("类型")
            owner_dept_id = task["owner_dept_id"]
            owner_changed = False
            if "owner_dept_id" in payload:
                try:
                    owner_dept_id = int(payload.get("owner_dept_id"))
                except (TypeError, ValueError):
                    raise AppError(422, "VALIDATION_ERROR", "请选择主办部门")
                owner = conn.execute(
                    "SELECT * FROM departments WHERE dept_id = ? AND active = 1", (owner_dept_id,)
                ).fetchone()
                if not owner or owner_dept_id == ROOT_DEPT_ID:
                    raise AppError(422, "VALIDATION_ERROR", "主办部门不存在或不可选")
                if owner_dept_id != task["owner_dept_id"]:
                    if stage not in ("pending_assign", "working"):
                        raise AppError(409, "STAGE_CONFLICT", "审核中不能变更主办部门，请先由当前审核人退回。")
                    if waiting_department(task):
                        raise AppError(409,"OFFICE_REQUIRED","请由工作组办公室指定经办部门")
                    owner_changed = True
                    updates["owner_dept_id"] = owner_dept_id
                    changes.append("主办部门")
            # 经办人更正：可同时指定主办部门在职成员为新经办人；改主办部门时原经办人不属于新部门则必须同时指定
            assignee_changed = False
            requested_assignee = payload.get("assignee_id")
            if requested_assignee not in (None, ""):
                if not isinstance(requested_assignee, str):
                    raise AppError(422, "VALIDATION_ERROR", "经办人参数不正确")
                if not task.get("assignee_id"):
                    raise AppError(422, "VALIDATION_ERROR", "事项尚未指定经办人，请使用“指定经办人”")
            if task.get("assignee_id"):
                current_in_dept = True
                if owner_changed:
                    current_in_dept = bool(conn.execute(
                        "SELECT 1 FROM memberships WHERE userid = ? AND dept_id = ?",
                        (task["assignee_id"], owner_dept_id),
                    ).fetchone())
                if requested_assignee and requested_assignee != task["assignee_id"]:
                    target = get_user(conn, requested_assignee)
                    if not target or not target["active"]:
                        raise AppError(422, "VALIDATION_ERROR", "经办人不存在或已停用")
                    if not conn.execute("SELECT 1 FROM memberships WHERE userid = ? AND dept_id = ?",
                                        (requested_assignee, owner_dept_id)).fetchone():
                        raise AppError(422, "VALIDATION_ERROR", "经办人须为主办部门在职成员")
                    updates["assignee_id"] = requested_assignee
                    changes.append(f"经办人由{task['assignee_name']}改为{target['name']}")
                    assignee_changed = True
                elif owner_changed and not current_in_dept:
                    raise AppError(422, "VALIDATION_ERROR",
                                   "当前经办人不属于新的主办部门，请同时指定新主办部门的经办人（assignee_id）")
            helper_ids = None
            current_helpers = get_helper_dept_ids(conn, task_id)
            if "helper_dept_ids" in payload:
                helper_ids = _parse_helper_ids(conn, payload.get("helper_dept_ids") or [], owner_dept_id)
                if sorted(helper_ids) != sorted(current_helpers):
                    changes.append("协办部门")
                else:
                    helper_ids = None
            elif owner_changed:
                helper_ids = [h for h in current_helpers if h != owner_dept_id]
            new_reviewer_id = task["reviewer_id"]
            if reviewer_id:
                target = _active_dept_member(conn, reviewer_id, owner_dept_id)
                new_reviewer_id = reviewer_id
                if new_reviewer_id != task["reviewer_id"]:
                    updates["reviewer_id"] = new_reviewer_id
                    changes.append(f"审核人改为{target['name']}")
            elif owner_changed:
                resolved = resolve_reviewer(conn, owner_dept_id)
                if not resolved:
                    raise AppError(422, "REVIEWER_UNRESOLVED", "新主办部门无法确定审核人，请同时指定 reviewer_id")
                new_reviewer_id = resolved["userid"]
                if new_reviewer_id != task["reviewer_id"]:
                    updates["reviewer_id"] = new_reviewer_id
                    changes.append(f"审核人改为{resolved['name']}")
            extra_note = _clean_text(note or payload.get("note"), "改期原因" if "due_on" in updates else "更正说明",
                                     required="due_on" in updates, max_len=1000)
            if not changes and helper_ids is None:
                raise AppError(422, "VALIDATION_ERROR", "请至少更正一项事项信息")
            ev_note = "更正：" + "、".join(changes) if changes else "更正协办部门"
            if extra_note:
                ev_note += f"。{extra_note}"
            new_assignee_name = task.get("assignee_name")
            updates["_helper_ids"] = helper_ids
            updates["_old_reviewer_id"] = task["reviewer_id"]
            updates["_old_assignee_id"] = task["assignee_id"] if assignee_changed else None
        elif action == "cancel":
            ev_note = _clean_text(note, "作废原因", max_len=1000)
            new_stage = "cancelled"
            new_assignee_name = None

        helper_ids_update = updates.pop("_helper_ids", None) if action == "amend" else None
        old_reviewer_id = updates.pop("_old_reviewer_id", None) if action == "amend" else None
        old_assignee_id = updates.pop("_old_assignee_id", None) if action == "amend" else None

        next_worker = updates.get("assignee_id", task["assignee_id"])
        if next_worker and updates.get("reviewer_id",task["reviewer_id"]) == next_worker and (
                "assignee_id" in updates or "reviewer_id" in updates):
            raise AppError(422,"SELF_REVIEW","经办人不能同时担任部门审核人")
        if "reviewer_id" in updates:
            reviewer = user_context(conn,updates["reviewer_id"])
            if not reviewer or (reviewer["is_exec"] and not reviewer["is_admin"]):
                raise AppError(422,"INVALID_REVIEWER","新审核人没有办理权限")
            if any(s["userid"]==updates["reviewer_id"] for s in signatures.participants(conn,task_id)):
                raise AppError(409,"SIGN_ACTIVE","不能将本轮签批人改为审核人")
        if action == "amend" and signatures.participants(conn,task_id):
            if helper_ids_update is not None or any(k in updates for k in ("reviewer_id","owner_dept_id","assignee_id","title","description")):
                raise AppError(409,"SIGN_ACTIVE","签批期间请先退回或撤回签批，再调整事项或责任人")
        if action == "amend" and stage not in ("working","pending_assign") and (
                set(updates) - {"due_on"} or helper_ids_update is not None):
            raise AppError(409, "STAGE_CONFLICT", "审核期间仅可调整截止日期，其他变更请先退回并重新提报")
        if action in ("approve_final","approve_dept"):
            # Protect in-flight legacy reviews changed before the review lock was introduced.
            submission = conn.execute("""SELECT id,actor_id FROM events WHERE task_id=? AND action='submit_close'
                ORDER BY id DESC LIMIT 1""",(task_id,)).fetchone()
            if submission:
                amendments = conn.execute("""SELECT action,note FROM events WHERE task_id=? AND id>?
                    AND action IN ('amend','transfer')""",(task_id,submission["id"])).fetchall()
                if submission["actor_id"] != task["assignee_id"] or any(
                        r["action"]=="transfer" or not r["note"].startswith("更正：截止日期由 ") or
                        "、" in r["note"].split("。",1)[0] for r in amendments):
                    raise AppError(409,"REVIEW_CHANGED","提交后事项或责任人已发生变更，请先退回并重新提交证明")
        if action in ("approve_final","approve_dept","confirm_progress") and not task["assignee_active"]:
            raise AppError(409, "STAGE_CONFLICT", "经办人已离岗，请先转交并重新提报")
        if {"owner_dept_id","reviewer_id","assignee_id"} & updates.keys():
            projected = dict(task, **updates)
            if new_stage != "final_review":
                projected["initial_approver"] = None
            if not final_reviewers(conn,projected):
                raise AppError(409,"NO_FINAL_REVIEWER","变更后没有独立复核人，请更换人选或补充管理员")
            members = assignee_candidates(conn, updates.get("owner_dept_id",task["owner_dept_id"]),
                                           updates.get("reviewer_id",task["reviewer_id"]))
            if not members and new_stage == "pending_assign" and not waiting_department(task):
                raise AppError(422, "NO_ASSIGNEE", "主办部门暂无可指定经办人")
            if "assignee_id" in updates and not any(m["userid"] == next_worker for m in members):
                raise AppError(422, "INVALID_ASSIGNEE", "所选成员不能办理该事项")
        if action in ("report","submit_close"):
            from . import drafts
            drafts.check_submission(conn,task,actor_id,action,payload,ev_note,link_files)

        material = set(updates) & {"title","description","source","occurred_on","type_id","owner_dept_id","assignee_id"}
        restart = bool(material and action in ("amend","transfer"))
        if action == "amend" and payload.get("correction_only") is True:
            if (not material or not material <= {"title","description"} or
                    not all(rounds.short_correction(task[k],updates[k]) for k in material)):
                raise AppError(422,"INVALID_CORRECTION","仅支持订正标题或描述中的单个错别字，其他调整请按事项变更办理")
            ev_note += "。管理员确认仅订正错别字，办理要求不变"
            restart = False
        if restart:
            ev_note += "。本次办理重新开始，旧证明仅供查阅"
        if new_stage not in TERMINAL_STAGES and (stage != new_stage or
                {"assignee_id","owner_dept_id","reviewer_id","type_id"} & updates.keys()):
            conn.execute("""UPDATE notifications SET status='cancelled',last_error='stage_changed',
                dedup_key=dedup_key || ':cancelled:' || id
                WHERE task_id=? AND kind='remind_regular' AND status IN ('pending','failed')""",(task_id,))
        if action == "reject":
            # Reopen just the current reporting slot, including quarterly/yearly returns.
            rule=reminder_rule(task)
            start=schedules.anchor(task)
            current=schedules.period(rule,now.date(),start)
            slot=schedules.slot(rule,start,now)
            prefix=(f"rem:{task_id}:monthly:{current}:" if is_annual(task) else
                    f"rem:{task_id}:regular:{slot:%Y%m%d%H%M}:" if slot else "none")
            conn.execute("""UPDATE notifications SET dedup_key=dedup_key || ':returned:' || id
                WHERE task_id=? AND kind='remind_regular' AND status='sent'
                AND dedup_key LIKE ? AND dedup_key NOT LIKE '%:returned:%'""",
                (task_id, prefix+"%"))
        if stage != new_stage:
            signatures.clear(conn,task_id)
        new_version = task["version"] + 1
        set_parts = ["stage = ?", "version = ?"]
        vals: list = [new_stage, new_version]
        for k, v in updates.items():
            set_parts.append(f"{k} = ?")
            vals.append(v)
        vals.append(task_id)
        snapshot_task(conn, task, now)
        if action == "route_dept":
            conn.execute("UPDATE digital_routes SET routed_at=? WHERE task_id=?",(to_iso(now),task_id))
            conn.execute("""UPDATE notifications SET status='cancelled',last_error='department_selected',
                          dedup_key=dedup_key || ':prior:' || id WHERE task_id=? AND status IN ('pending','failed')
                          AND kind NOT IN ('helper_notice','helper_removed')""",(task_id,))
        if new_stage in TERMINAL_STAGES:
            conn.execute("DELETE FROM editor_drafts WHERE draft_key IN (?,?)",
                         (f"fill-{task_id}-close",f"fill-{task_id}-progress"))
        conn.execute(f"UPDATE tasks SET {', '.join(set_parts)} WHERE id = ?", vals)

        if "reviewer_id" in updates:
            conn.execute("DELETE FROM reviewer_holds WHERE task_id=?", (task_id,))
        if helper_ids_update is not None:
            old_cc = {m["userid"] for h in current_helpers for m in helper_recipients(conn,h)}
            new_cc = {m["userid"] for h in helper_ids_update for m in helper_recipients(conn,h)}
            _replace_helpers(conn, task_id, helper_ids_update)

        event_id = _insert_event(conn, task_id, action, actor_id, ev_note, stage, new_stage, now)
        schedules.record(conn,task,reminder_rule(task),event_id,action,now)
        if restart:
            rounds.record(conn,task_id,event_id,to_iso(now),task["title"],ev_note)
        if helper_ids_update is not None:
            for uid in old_cc - new_cc:
                conn.execute("""UPDATE notifications SET status='cancelled',last_error='helper_changed'
                    WHERE task_id=? AND recipient_id=? AND kind='helper_notice' AND status IN ('pending','failed')""",(task_id,uid))
            if notify:
                notify_helpers(conn,task_id,new_cc-old_cc,event_id,now)
        for fid in link_files:
            conn.execute("INSERT INTO event_files (event_id, file_id) VALUES (?, ?)", (event_id, fid))

        # 更换责任人后，即使阶段未变，也不能继续向原办理人投递旧待办。
        for field in ("assignee_id", "reviewer_id"):
            if field in updates and task.get(field) and task[field] != updates[field]:
                conn.execute(
                    """UPDATE notifications SET status='cancelled', last_error='recipient_changed',
                       dedup_key=dedup_key || ':cancelled:' || id
                       WHERE task_id=? AND recipient_id=? AND status IN ('pending','failed')""",
                    (task_id, task[field]),
                )
        if "due_on" in updates:
            conn.execute(
                """UPDATE notifications SET status='cancelled', last_error='due_changed',
                       dedup_key=dedup_key || ':cancelled:' || id
                   WHERE task_id=? AND kind IN ('remind_regular','remind_upcoming','remind_overdue')
                   AND status IN ('pending','failed')""", (task_id,)
            )
        if restart:
            conn.execute("""UPDATE notifications SET status='cancelled', last_error='assignment_changed'
                WHERE task_id=? AND kind IN ('rejected','progress_confirmed')
                  AND status IN ('pending','failed')""",(task_id,))
        if restart or "title" in updates:
            # Release only open slots. Keep prior cancellation reasons and sent history intact.
            conn.execute("""UPDATE notifications SET status='cancelled', last_error='assignment_changed',
                       dedup_key=dedup_key || ':prior:' || id
                   WHERE task_id=? AND kind IN ('remind_upcoming','remind_overdue')
                   AND status IN ('pending','failed')""", (task_id,))
        if action in ("approve_final", "cancel"):
            conn.execute(
                """UPDATE notifications SET status = 'cancelled', last_error = ?
                   WHERE task_id = ? AND status IN ('pending', 'failed')""",
                ("task_closed" if action == "approve_final" else "task_cancelled", task_id),
            )
        else:
            # 阶段推进后，尚未发出的旧阶段待办通知作废，避免接收人收到已过期的待办
            for kind, need_stage in TODO_STAGE_BY_KIND.items():
                if need_stage != new_stage:
                    conn.execute(
                        """UPDATE notifications SET status = 'cancelled', last_error = 'stage_changed'
                           WHERE task_id = ? AND kind = ? AND status IN ('pending', 'failed')""",
                        (task_id, kind),
                    )
            # 离开“推进中”后，此前未发出的填写类通知（指派 / 确认进度 / 退回）同样过期
            if new_stage != "working":
                fill_ph = ",".join("?" * len(FILL_NOTIFY_KINDS))
                conn.execute(
                    f"""UPDATE notifications SET status = 'cancelled', last_error = 'stage_changed'
                        WHERE task_id = ? AND kind IN ({fill_ph}) AND status IN ('pending', 'failed')""",
                    (task_id, *FILL_NOTIFY_KINDS),
                )
        if notify:
            _notify_for_event(conn, task_id, event_id, action, actor["name"], now, note=ev_note,
                              new_assignee=(new_assignee_name if action in ("assign", "transfer", "amend") else None),
                              assignee_changed=bool(old_assignee_id))
            if action == "amend" and old_reviewer_id and old_reviewer_id != (updates.get("reviewer_id") or task["reviewer_id"]):
                amended = _fetch_task_row(conn, task_id)
                link = notification_fallback_link(conn, amended, old_reviewer_id)
                enqueue_notification(
                    conn, task_id=task_id, recipient_id=old_reviewer_id, kind="task_amended",
                    content=_msg(amended, "事项主办部门或审核人已调整，您不再担任该事项审核人。", link),
                    link=link,
                    dedup_key=f"evt:{event_id}:task_amended:{old_reviewer_id}:old",
                    now=now,
                )
            if action == "amend" and old_assignee_id and old_assignee_id != (updates.get("assignee_id") or task["assignee_id"]):
                amended = _fetch_task_row(conn, task_id)
                link = notification_fallback_link(conn, amended, old_assignee_id)
                enqueue_notification(
                    conn, task_id=task_id, recipient_id=old_assignee_id, kind="task_amended",
                    content=_msg(amended, "该事项经办人已调整，您不再担任经办人。", link),
                    link=link,
                    dedup_key=f"evt:{event_id}:task_amended:{old_assignee_id}:old_assignee",
                    now=now,
                )

    return {"id": task_id, "stage": new_stage, "version": new_version,
            "closed_at": updates.get("closed_at")}


def sync_open_reviewers(conn, actor_id: str, *, dept_id: int | None = None,
                        now: datetime | None = None, notify: bool = True) -> dict:
    """将未销号、未作废事项的审核人同步为当前部门解析结果。逐条写事件。"""
    now = now or now_bj()
    actor = user_context(conn, actor_id)
    if not actor:
        raise AppError(401, "UNAUTHENTICATED", "请先登录")
    if not actor["is_admin"]:
        raise AppError(403, "FORBIDDEN", "仅战略经营部管理员可同步审核人")
    sql = "SELECT id, owner_dept_id, reviewer_id, version, stage FROM tasks WHERE stage NOT IN ('closed', 'cancelled')"
    params: list = []
    if dept_id:
        sql += " AND owner_dept_id = ?"
        params.append(int(dept_id))
    rows = conn.execute(sql + " ORDER BY id", params).fetchall()
    updated = []
    skipped = []
    for row in rows:
        resolved = resolve_reviewer(conn, row["owner_dept_id"])
        if not resolved:
            skipped.append({"id": row["id"], "reason": "REVIEWER_UNRESOLVED"})
            continue
        if resolved["userid"] == row["reviewer_id"]:
            continue
        try:
            apply_action(conn,row["id"],actor_id,action="reassign_reviewer",version=row["version"],
                         reviewer_id=resolved["userid"],now=now,notify=notify)
        except AppError as exc:
            if exc.status_code not in (409,422):
                raise
            skipped.append({"id":row["id"],"reason":exc.code,"message":exc.message})
            continue
        updated.append({"id": row["id"], "reviewer_id": resolved["userid"]})
    return {"updated": updated, "updated_count": len(updated), "skipped": skipped, "skipped_count": len(skipped), "unchanged_count":len(rows)-len(updated)-len(skipped)}


# ---------------------------------------------------------------------------
# 首页数据（待我处理 / 我经手的 / 已办结 + 近期截止 + 退回提醒）
# ---------------------------------------------------------------------------

def _due_filter_ok(task: dict, due_filter: str | None, today: date) -> bool:
    if not due_filter or due_filter == "all":
        return True
    due = date.fromisoformat(task["due_on"])
    delta = (due - today).days
    if due_filter == "overdue":
        return task["stage"] not in TERMINAL_STAGES and delta < 0
    if due_filter == "today":
        return delta == 0
    if due_filter == "3d":
        return 0 <= delta <= 3
    if due_filter == "7d":
        return 0 <= delta <= 7
    if due_filter == "month":
        return due.year == today.year and due.month == today.month
    return True


def home_data(conn, user: dict, *, today: date | None = None, type_id: int | None = None,
              dept_id: int | None = None, due_filter: str | None = None) -> dict:
    today = today or today_bj()
    rel_sql, rel_params = related_clause(conn, user)
    rows = conn.execute(_TASK_SELECT + " WHERE " + rel_sql +
                        " ORDER BY CASE WHEN t.stage IN ('closed', 'cancelled') THEN 1 ELSE 0 END, t.due_on ASC, t.id ASC",
                        rel_params).fetchall()
    tasks = [dict(r) for r in rows]
    ids = [t["id"] for t in tasks]
    helpers = _helpers_map(conn, ids)
    last_events = _last_events_map(conn, ids)
    mode_events = _last_meaningful_events_map(conn, ids)
    pending_by_task = {t["id"]: pending_reject_event(mode_events.get(t["id"]), t["stage"]) for t in tasks}
    decorated = [
        decorate_task(t, helpers.get(t["id"], []), last_events.get(t["id"]), user, today,
                      pending_by_task.get(t["id"]))
        for t in tasks
    ]
    todo_all, related_all, closed_all = [], [], []
    for task,d in zip(tasks,decorated):
        d["report_period"]=reminder_rule(task)["period"]
        d["month_done"] = is_annual(task) and d["assignee_id"] == user["userid"] and monthly_confirmed(conn,task,today)
        if d["month_done"]:
            d["my_action"] = primary_action(user,task,[])
            related_all.append(d)
        elif d["stage"] in TERMINAL_STAGES:
            closed_all.append(d)
        elif any(a in d["allowed_actions"] for a in
                 ("route_dept", "assign", "report", "submit_close", "confirm_progress", "approve_dept", "approve_final","sign")):
            todo_all.append(d)
        else:
            related_all.append(d)
    # 退回提醒：最近一条推进类事件为退回且尚未销号 / 作废的相关事项
    # 近期截止：本人经办或本人审核、未销号、7 天内到期（含今天）
    upcoming = []
    for d in decorated:
        if d["stage"] in TERMINAL_STAGES:
            continue
        if d["assignee_id"] != user["userid"] and d["reviewer_id"] != user["userid"]:
            continue
        delta = (date.fromisoformat(d["due_on"]) - today).days
        if 0 <= delta <= 7:
            upcoming.append(d)
    upcoming.sort(key=lambda x: (x["due_on"], x["id"]))
    upcoming = upcoming[:6]
    rejects = []
    for d in decorated:
        le = pending_by_task.get(d["id"])
        if not le:
            continue
        rejects.append({
            "id": d["id"], "title": d["title"], "code": d["code"],
            "note": le["note"], "actor_name": le["actor_name"],
            "time_text": le["created_at"][5:16].replace("T", " "),
            "href": fill_href(d["id"], le) if d["assignee_id"] == user["userid"] else f"/tasks/{d['id']}",
            "action_label": "去补充" if d["assignee_id"] == user["userid"] else "查看",
        })
    rejects.sort(key=lambda r: r["time_text"], reverse=True)

    def apply_filters(items: list[dict]) -> list[dict]:
        out = []
        for d in items:
            if type_id and d["type_id"] != int(type_id):
                continue
            if dept_id and d["owner_dept_id"] != int(dept_id):
                continue
            if not _due_filter_ok(d, due_filter, today):
                continue
            out.append(d)
        return out

    # 排序：待办逾期优先，再按截止日升序；其余按截止日升序；已办结按销号时间倒序
    todo_all.sort(key=lambda d: (0 if d["is_overdue"] else 1, d["due_on"], d["id"]))
    related_all.sort(key=lambda d: (d["due_on"], d["id"]))
    closed_all.sort(key=lambda d: (d.get("closed_at") or "", d["id"]), reverse=True)

    n_pending = sum(1 for d in decorated if d["stage"] == "pending_assign")
    n_final = sum(1 for d in decorated if d["stage"] == "final_review")

    # 横幅摘要（真实数据）
    n_todo = len(todo_all)
    n_overdue = sum(1 for d in todo_all if d["is_overdue"])
    if n_todo == 0:
        if user.get("is_admin") and n_pending:
            summary = f"当前没有待复核事项，还有 {n_pending} 项待指定经办人。"
        elif related_all:
            summary = f"当前没有待你处理的事项，{len(related_all)} 项正由他人办理中。"
        else:
            summary = "当前没有待你处理的事项。"
    else:
        summary = f"今天要办 {n_todo} 项"
        extras = []
        if user.get("is_admin"):
            if n_pending:
                extras.append(f"{n_pending} 项待指定经办人")
            if n_final:
                extras.append(f"{n_final} 项待复核销号")
        if n_overdue:
            extras.append(f"{n_overdue} 项已逾期")
        if extras:
            summary += "，其中 " + "、".join(extras)
        upcoming_due = [d["due_on"] for d in todo_all if not d["is_overdue"]]
        if upcoming_due:
            summary += f"，最近一项 {md(date.fromisoformat(min(upcoming_due)))} 截止。"
        elif n_overdue:
            summary += "，均已逾期，请尽快办理。"
        else:
            summary += "。"
    return {
        "today": today,
        "todo": apply_filters(todo_all),
        "overdue_total": n_overdue,
        "related": apply_filters(related_all),
        "closed": apply_filters(closed_all),
        "counts": {
            "todo": len(todo_all), "related": len(related_all), "closed": len(closed_all),
            "pending_assign": n_pending, "final_review": n_final,
        },
        "summary": summary,
        "upcoming": upcoming,
        "rejects": rejects[:5],
    }


# ---------------------------------------------------------------------------
# 统计口径
# ---------------------------------------------------------------------------

def _rate_text(value: float | None) -> str:
    return "—" if value is None else f"{value:.1f}%"


def _empty_acc() -> dict:
    return {"tasks": 0, "expired": 0, "closed": 0, "on_time": 0, "closed_any": 0,
            "submitted_on_time": 0, "overdue_open": 0}


def _acc_task(acc: dict, t: dict, as_of: date) -> None:
    due = date.fromisoformat(t["due_on"])
    closed_date = iso_to_date(t["closed_at"]) if t["stage"] == "closed" and t.get("closed_at") else None
    acc["tasks"] += 1
    if closed_date is not None and closed_date <= as_of:
        acc["closed_any"] += 1
    expired = due <= as_of
    if expired:
        acc["expired"] += 1
        if due < as_of and (closed_date is None or closed_date > as_of):
            acc["overdue_open"] += 1
        if closed_date is not None and closed_date <= as_of:
            acc["closed"] += 1
            if closed_date <= due:
                acc["on_time"] += 1
        submit_at = t.get("last_submit_close_at")
        if submit_at:
            submit_date = iso_to_date(submit_at)
            if submit_date <= as_of and submit_date <= due:
                acc["submitted_on_time"] += 1


def _acc_finalize(acc: dict) -> dict:
    e, c, o = acc["expired"], acc["closed"], acc["on_time"]
    close_rate = round(c * 100.0 / e, 1) if e else None
    on_time_rate = round(o * 100.0 / e, 1) if e else None
    submitted = acc.get("submitted_on_time", 0)
    submitted_rate = round(submitted * 100.0 / e, 1) if e else None
    return {
        **acc,
        "overdue_closed": c - o,
        "due_today_open": e - c - acc["overdue_open"],
        "not_due": acc["tasks"] - e,
        "closed_all": acc["closed_any"],
        "in_progress": acc["tasks"] - acc["closed_any"],
        "close_rate": close_rate,
        "close_rate_text": _rate_text(close_rate),
        "on_time_rate": on_time_rate,
        "on_time_rate_text": _rate_text(on_time_rate),
        "submitted_on_time": submitted,
        "submitted_on_time_rate": submitted_rate,
        "submitted_on_time_rate_text": _rate_text(submitted_rate),
    }


def compute_stats(conn, as_of: date | str | None = None, dept_id: int | None = None,
                  type_id: int | None = None, restrict_dept_ids: list[int] | None = None,
                  *, since: date | None = None, matrix: bool = False) -> dict:
    """统计口径：
    - 分母 = 统计日（as_of）已到期事项（due_on <= as_of）
    - 闭环数 = 其中在统计日前已复核销号（closed_on <= as_of）的事项
    - 按时数 = 其中销号日 <= 截止日（截止日当天仍算按期）的事项
    - 闭环率 = 闭环数 / 到期数；如期闭环率 = 按时数 / 到期数；分母为零显示 "—"
    - 部门统计按主办部门归属，协办不重复计数
    - 作废事项不计入统计
    - submitted_on_time：经办人最近一次申请闭环日 ≤ 截止日（不替代销号口径）
    """
    if isinstance(as_of, str) and as_of:
        as_of_date = date.fromisoformat(as_of)
    elif isinstance(as_of, date):
        as_of_date = as_of
    else:
        as_of_date = today_bj()

    where = ["t.stage != 'cancelled'", "t.occurred_on <= ?"]
    params: list = [as_of_date.isoformat()] * 4
    if since:
        where.append("t.occurred_on >= ?")
        params.append(since.isoformat())
    if dept_id:
        where.append("t.owner_dept_id = ?")
        params.append(int(dept_id))
    if type_id:
        where.append("t.type_id = ?")
        params.append(int(type_id))
    if restrict_dept_ids is not None:
        if restrict_dept_ids:
            where.append(f"t.owner_dept_id IN ({','.join('?' * len(restrict_dept_ids))})")
            params.extend(restrict_dept_ids)
        else:
            where.append("1=0")
    prefix = _as_of_tasks("?")
    source = "dated_tasks t JOIN departments d ON d.dept_id=t.owner_dept_id"
    name_col, sort_col = "d.name", "d.sort"
    if config.MDM_PILOTS is not None and not isinstance(conn, db.Rehearsal):
        # Aggregate before filtering, so a child cannot widen the viewer's scope.
        prefix = DIRECTORY + ", " + prefix.removeprefix("WITH ") + """
        , reporting_tasks AS (
            SELECT t.id,t.stage,t.due_on,t.closed_at,t.type_id,t.assignee_id,t.occurred_on,
                   COALESCE(CAST(r.target AS BIGINT),t.owner_dept_id) AS owner_dept_id,
                   COALESCE(u.name,d.name) AS report_name,d.sort AS report_sort
            FROM dated_tasks t JOIN departments d ON d.dept_id=t.owner_dept_id
            JOIN org_routes r ON r.code=CAST(t.owner_dept_id AS TEXT)
            LEFT JOIN org_units u ON u.code=r.target
        ) """
        source = "reporting_tasks t"
        name_col, sort_col = "t.report_name", "t.report_sort"
    rows = conn.execute(
        prefix + f"""SELECT t.id, t.stage, t.due_on, t.closed_at, t.owner_dept_id, t.type_id,
                  {name_col} AS dept_name, {sort_col} AS dept_sort, tt.name AS type_name,
                  (SELECT MAX(e.created_at) FROM events e
                   WHERE e.task_id = t.id AND e.actor_id=t.assignee_id AND e.action='submit_close'
                     AND substr(e.created_at,1,10)<=? AND e.id>COALESCE((
                         SELECT MAX(r.event_id) FROM task_rounds r
                         WHERE r.task_id=t.id AND substr(r.changed_at,1,10)<=?),0)) AS last_submit_close_at
           FROM {source}
           JOIN task_types tt ON tt.id = t.type_id
           WHERE """ + " AND ".join(where),
        params,
    ).fetchall()
    totals = _empty_acc()
    by_dept: dict[int, dict] = {}
    by_type: dict[int, dict] = {}
    status_counts = {"open": 0, "overdue_open": 0, "on_time_closed": 0, "late_closed": 0}
    for r in rows:
        t = dict(r)
        _acc_task(totals, t, as_of_date)
        acc_d = by_dept.setdefault(t["owner_dept_id"], {
            "dept_id": t["owner_dept_id"], "dept_name": t["dept_name"], "sort": t["dept_sort"],
            **_empty_acc()})
        _acc_task(acc_d, t, as_of_date)
        if matrix:
            cell = acc_d.setdefault("cells", {}).setdefault(t["type_id"], _empty_acc())
            _acc_task(cell, t, as_of_date)
        acc_t = by_type.setdefault(t["type_id"], {
            "type_id": t["type_id"], "type_name": t["type_name"], **_empty_acc()})
        _acc_task(acc_t, t, as_of_date)
        # 统计日视角的展示状态
        due = date.fromisoformat(t["due_on"])
        closed_date = iso_to_date(t["closed_at"]) if t["stage"] == "closed" and t.get("closed_at") else None
        closed_by = closed_date is not None and closed_date <= as_of_date
        if closed_by:
            status_counts["on_time_closed" if closed_date <= due else "late_closed"] += 1
        elif due < as_of_date:
            status_counts["overdue_open"] += 1
        else:
            status_counts["open"] += 1

    dept_list = []
    for acc in by_dept.values():
        fin = _acc_finalize(acc)
        if matrix:
            fin["cells"] = {k:_acc_finalize(v) for k,v in fin["cells"].items()}
        fin["name"] = fin.pop("dept_name")
        dept_list.append(fin)
    dept_list.sort(key=lambda x: (-x["expired"], -x["tasks"], x["sort"], x["dept_id"]))

    type_list = []
    for acc in sorted(by_type.values(), key=lambda x: x["type_id"]):
        fin = _acc_finalize(acc)
        fin["name"] = fin.pop("type_name")
        type_list.append(fin)

    return {
        "as_of": as_of_date.isoformat(),
        "scope": {"dept_id": dept_id, "type_id": type_id},
        "totals": _acc_finalize(totals),
        "by_dept": dept_list,
        "by_type": type_list,
        "status_counts": status_counts,
        "status_labels": DISPLAY_STATUS_LABELS,
    }


def stats_banner_summary(stats: dict) -> str:
    t = stats["totals"]
    return (f"统计日 {stats['as_of']} · 已到期 {t['expired']} 项 · 闭环率 {t['close_rate_text']}"
            f" · 如期闭环率 {t['on_time_rate_text']}")


# ---------------------------------------------------------------------------
# 事项类型与提醒规则
# ---------------------------------------------------------------------------

def validate_reminder(raw) -> dict:
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raw = {}
        else:
            try:
                raw = json.loads(text)
            except ValueError:
                raise AppError(422, "VALIDATION_ERROR", "提醒规则必须是合法的 JSON")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise AppError(422, "VALIDATION_ERROR", "提醒规则格式不正确")
    period = raw.get("period")
    if period not in ("weekly", "monthly", "interval", "quarterly", "yearly", "deadline"):
        raise AppError(422, "VALIDATION_ERROR", "不支持的催报频率")
    time_text = str(raw.get("time", "09:00"))
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", time_text):
        raise AppError(422, "VALIDATION_ERROR", "提醒时间 time 格式应为 HH:MM")
    out = {"period": period, "time": time_text}
    for key in ("day","weekday","month","quarter_month","every_days","lead_days","overdue_every_days"):
        if key in raw and not re.fullmatch(r"[0-9]{1,3}",str(raw[key])):
            raise AppError(422,"VALIDATION_ERROR","周期参数必须是整数")
    if period == "weekly":
        try:
            weekday = int(raw.get("weekday"))
        except (TypeError, ValueError):
            raise AppError(422, "VALIDATION_ERROR", "周度提醒需设置 weekday（1-7，周一为 1）")
        if not 1 <= weekday <= 7:
            raise AppError(422, "VALIDATION_ERROR", "weekday 取值范围为 1-7（周一为 1）")
        out["weekday"] = weekday
    elif period in ("monthly","quarterly","yearly"):
        if period!="monthly":
            field,limit=("month",12) if period=="yearly" else ("quarter_month",3)
            if not re.fullmatch(r"[0-9]{1,2}",str(raw.get(field))) or not 1<=int(raw[field])<=limit:
                raise AppError(422,"VALIDATION_ERROR","请核对催报月份")
            out[field]=int(raw[field])
        try:
            day = int(raw.get("day"))
        except (TypeError, ValueError):
            raise AppError(422, "VALIDATION_ERROR", "月度提醒需设置 day（1-31）")
        if not 1 <= day <= 31:
            raise AppError(422, "VALIDATION_ERROR", "月度提醒日期 day 取值范围为 1-31")
        out["day"] = day
    elif period=="interval":
        try:
            every = int(raw.get("every_days"))
        except (TypeError, ValueError):
            raise AppError(422, "VALIDATION_ERROR", "自定义周期需设置 every_days（间隔天数）")
        if not 1 <= every <= 365:
            raise AppError(422, "VALIDATION_ERROR", "间隔天数 every_days 取值范围为 1-365")
        out["every_days"] = every
    try:
        lead_days = int(raw.get("lead_days", 3))
    except (TypeError, ValueError):
        raise AppError(422, "VALIDATION_ERROR", "提前预警天数 lead_days 必须为整数")
    if not 0 <= lead_days <= 60:
        raise AppError(422, "VALIDATION_ERROR", "提前预警天数 lead_days 取值范围为 0-60")
    try:
        overdue_every = int(raw.get("overdue_every_days", 1))
    except (TypeError, ValueError):
        raise AppError(422, "VALIDATION_ERROR", "逾期提醒间隔 overdue_every_days 必须为整数")
    if not 1 <= overdue_every <= 90:
        raise AppError(422, "VALIDATION_ERROR", "逾期提醒间隔 overdue_every_days 取值范围为 1-90")
    if "annual_followup" in raw:
        if not isinstance(raw["annual_followup"], bool):
            raise AppError(422, "VALIDATION_ERROR","年度催报设置必须为开关")
        out["annual_followup"] = raw["annual_followup"]
    out["lead_days"] = lead_days
    out["overdue_every_days"] = overdue_every
    return out


def reminder_text(rule: dict) -> str:
    if rule.get("period") == "weekly":
        wd = ["一", "二", "三", "四", "五", "六", "日"][int(rule.get("weekday", 1)) - 1]
        base = f"每周{wd} {rule.get('time', '09:00')}"
    elif rule.get("period") == "monthly":
        base = f"每月 {rule.get('day', 1)} 日 {rule.get('time', '09:00')}"
    elif rule.get("period") == "interval":
        base = f"每 {rule.get('every_days', 7)} 天 {rule.get('time', '09:00')}"
    else:
        base = schedules.label(rule)
    lead = int(rule.get("lead_days", 3) or 0)
    overdue_every = int(rule.get("overdue_every_days", 1) or 1)
    if rule.get("period") != "deadline" and rule.get("annual_followup"):
        base += " · 首催成功满 3 天且仍在本期和截止日内才追催"
    return f"{base} · 提前 {lead} 天预警 · 逾期每 {overdue_every} 天提醒"


def task_type_to_dict(row) -> dict:
    rule = reminder_rule(dict(row))
    try:
        normalized = validate_reminder(rule)
    except AppError:
        normalized = rule
    return {
        "id": row["id"],
        "name": row["name"],
        "reminder_json": normalized,
        "reminder_text": reminder_text(normalized),
        "active": bool(row["active"]),
    }


def list_task_types(conn) -> list[dict]:
    rows = conn.execute("SELECT * FROM task_types ORDER BY id").fetchall()
    return [task_type_to_dict(r) for r in rows]


def create_task_type(conn, actor_id: str, data: dict) -> dict:
    actor = user_context(conn, actor_id)
    if not actor:
        raise AppError(401, "UNAUTHENTICATED", "请先登录")
    if not actor["is_admin"]:
        raise AppError(403, "FORBIDDEN", "仅战略经营部可配置事项类型")
    name = _clean_text(data.get("name"), "类型名称", max_len=30)
    rule = validate_reminder(data.get("reminder_json"))
    active = 1 if data.get("active", True) else 0
    with db.tx(conn):
        dup = conn.execute("SELECT 1 FROM task_types WHERE name = ?", (name,)).fetchone()
        if dup:
            raise AppError(422, "VALIDATION_ERROR", "类型名称已存在")
        cur = conn.execute(
            "INSERT INTO task_types (name, reminder_json, active) VALUES (?, ?, ?) RETURNING id",
            (name, json.dumps(rule, ensure_ascii=False), active),
        )
        row = conn.execute("SELECT * FROM task_types WHERE id = ?", (cur.fetchone()["id"],)).fetchone()
    return task_type_to_dict(row)


def update_task_type(conn, actor_id: str, type_id: int, data: dict) -> dict:
    actor = user_context(conn, actor_id)
    if not actor:
        raise AppError(401, "UNAUTHENTICATED", "请先登录")
    if not actor["is_admin"]:
        raise AppError(403, "FORBIDDEN", "仅战略经营部可配置事项类型")
    with db.tx(conn):
        row = conn.execute("SELECT * FROM task_types WHERE id = ?", (type_id,)).fetchone()
        if not row:
            raise AppError(404, "NOT_FOUND", "事项类型不存在")
        name = row["name"]
        if "name" in data and data["name"] is not None:
            name = _clean_text(data["name"], "类型名称", max_len=30)
            dup = conn.execute("SELECT 1 FROM task_types WHERE name = ? AND id != ?", (name, type_id)).fetchone()
            if dup:
                raise AppError(422, "VALIDATION_ERROR", "类型名称已存在")
        rule_json = row["reminder_json"]
        if "reminder_json" in data and data["reminder_json"] is not None:
            rule = validate_reminder(data["reminder_json"])
            if "annual_followup" not in rule and reminder_rule(dict(row)).get("annual_followup"):
                rule["annual_followup"] = True
            rule_json = json.dumps(rule, ensure_ascii=False)
        active = row["active"]
        if "active" in data and data["active"] is not None:
            active = 1 if data["active"] else 0
        schedules.upgrade(conn)
        conn.execute("UPDATE task_types SET name = ?, reminder_json = ?, active = ? WHERE id = ?",
                     (name, rule_json, active, type_id))
        row = conn.execute("SELECT * FROM task_types WHERE id = ?", (type_id,)).fetchone()
    return task_type_to_dict(row)


# ---------------------------------------------------------------------------
# 角色授权
# ---------------------------------------------------------------------------

def set_user_roles(conn, actor_id: str, target_userid: str, data: dict) -> dict:
    actor = user_context(conn, actor_id)
    if not actor:
        raise AppError(401, "UNAUTHENTICATED", "请先登录")
    if not actor["is_admin"]:
        raise AppError(403, "FORBIDDEN", "仅战略经营部管理员可授权角色")
    target = get_user(conn, target_userid)
    if not target:
        raise AppError(404, "NOT_FOUND", "成员不存在")
    roles_in = data.get("roles")
    if not isinstance(roles_in, list):
        raise AppError(422, "VALIDATION_ERROR", "roles 必须为数组，如 [{\"role\":\"reviewer\",\"scope_dept_id\":12}]")
    normalized: list[tuple[str, int]] = []
    for item in roles_in:
        if not isinstance(item, dict):
            raise AppError(422, "VALIDATION_ERROR", "角色项格式不正确")
        role = item.get("role")
        if role not in ("admin", "exec", "reviewer"):
            raise AppError(422, "VALIDATION_ERROR", "role 仅支持 admin / exec / reviewer")
        scope = item.get("scope_dept_id")
        if role == "reviewer":
            try:
                scope_int = int(scope)
            except (TypeError, ValueError):
                raise AppError(422, "VALIDATION_ERROR", "指定审核人必须填写 scope_dept_id")
            d = conn.execute("SELECT 1 FROM departments WHERE dept_id = ? AND active = 1", (scope_int,)).fetchone()
            if not d or scope_int == ROOT_DEPT_ID:
                raise AppError(422, "VALIDATION_ERROR", "scope_dept_id 对应的部门不存在")
            pair = ("reviewer", scope_int)
        elif role == "admin":
            if scope not in (None, "", 0, "0"):
                try:
                    if int(scope) not in (0,):
                        raise AppError(422, "VALIDATION_ERROR", "admin 角色的部门范围只能为全公司（0 或留空）")
                except (TypeError, ValueError):
                    raise AppError(422, "VALIDATION_ERROR", "部门范围格式不正确")
            pair = ("admin", 0)
        else:
            if scope in (None, "", 0, "0"):
                pair = ("exec", 0)
            else:
                try:
                    scope_int = int(scope)
                except (TypeError, ValueError):
                    raise AppError(422, "VALIDATION_ERROR", "部门范围格式不正确")
                d = conn.execute("SELECT 1 FROM departments WHERE dept_id = ? AND active = 1", (scope_int,)).fetchone()
                if not d or scope_int == ROOT_DEPT_ID:
                    raise AppError(422, "VALIDATION_ERROR", "scope_dept_id 对应的部门不存在")
                pair = ("exec", scope_int)
        if pair not in normalized:
            normalized.append(pair)
    with db.tx(conn):
        if any(r in ("admin", "exec") for r, _ in normalized) and conn.execute(
            "SELECT 1 FROM task_signers WHERE userid=? LIMIT 1", (target_userid,)
        ).fetchone():
            raise AppError(409, "SIGN_ACTIVE", "该成员仍参与签批，请先完成审核或退回事项再调整角色")
        if any(r == "admin" for r, _ in normalized) is False:
            other = conn.execute(
                "SELECT COUNT(*) AS c FROM roles r JOIN users u ON u.userid = r.userid WHERE r.role = 'admin' AND r.userid != ? AND u.active = 1",
                (target_userid,),
            ).fetchone()["c"]
            was_admin = conn.execute(
                "SELECT 1 FROM roles WHERE userid = ? AND role = 'admin'", (target_userid,)
            ).fetchone()
            if was_admin and other == 0:
                raise AppError(422, "VALIDATION_ERROR", "至少保留一名战略经营部管理员")
        conn.execute("DELETE FROM roles WHERE userid = ?", (target_userid,))
        for role, scope in normalized:
            conn.execute("INSERT INTO roles (userid, role, scope_dept_id) VALUES (?, ?, ?)", (target_userid, role, scope))
    return {
        "userid": target_userid,
        "roles": [{"role": r, "scope_dept_id": (0 if r == "admin" else s)} for r, s in normalized],
    }


# ---------------------------------------------------------------------------
# 附件上传与下载鉴权
# ---------------------------------------------------------------------------

_SAFE_EXT_RE = re.compile(r"[^A-Za-z0-9.]")


def _safe_filename(filename: str) -> str:
    raw = (filename or "").replace("\\", "/").split("/")[-1].strip()
    raw = re.sub(r"[\x00-\x1f]", "", raw) or "未命名文件"
    if len(raw) > 120:
        stem, dot, ext = raw.rpartition(".")
        raw = (stem[: 120 - len(ext) - 1] + dot + ext) if dot and len(ext) <= 10 else raw[:120]
    return raw


def create_file(conn, uploader_id: str, filename: str, content: bytes, purpose: str,
                task_id: int | str | None = None, content_type: str = "", round_id: int | None = None,
                now: datetime | None = None) -> dict:
    now = now or now_bj()
    actor = user_context(conn, uploader_id)
    if not actor:
        raise AppError(401, "UNAUTHENTICATED", "请先登录")
    if purpose not in ("minutes", "proof"):
        raise AppError(422, "VALIDATION_ERROR", "purpose 仅支持 minutes 或 proof")
    name = _safe_filename(filename)
    ext = ("." + name.rsplit(".", 1)[1].lower()) if "." in name else ""
    if ext not in config.ALLOWED_UPLOAD_EXTS:
        raise AppError(422, "VALIDATION_ERROR", "不支持的文件类型，请上传 PDF、Word、Excel、图片或文本文件")
    if not content:
        raise AppError(422, "VALIDATION_ERROR", "文件内容为空")
    if len(content) > config.MAX_UPLOAD_BYTES:
        raise AppError(413, "FILE_TOO_LARGE", f"单个文件不能超过 {config.MAX_UPLOAD_BYTES // (1024 * 1024)}MB")

    task_id_int: int | None = None
    if purpose == "minutes":
        if not actor["can_create"]:
            raise AppError(403, "FORBIDDEN", "仅战略经营部可上传会议纪要")
    else:
        try:
            task_id_int = int(task_id)
        except (TypeError, ValueError):
            raise AppError(422, "VALIDATION_ERROR", "上传证明附件必须提供 task_id")
        task = _fetch_task_row(conn, task_id_int)
        if not task:
            raise AppError(404, "TASK_NOT_FOUND", "事项不存在")
        if task["assignee_id"] != uploader_id or not task["assignee_active"]:
            raise AppError(403, "FORBIDDEN", "仅经办人可上传证明附件")
        if task["stage"] != "working":
            raise AppError(409, "STAGE_CONFLICT", "当前阶段无需上传证明附件")

        upload_round = rounds.boundary(conn, task_id_int)
        if round_id is not None and round_id != upload_round:
            raise AppError(409,"WORK_CHANGED","事项已变更，请先核对最新内容再上传证明")

    with db.tx(conn):
        if purpose=="proof":
            current = get_task_row_or_404(conn, task_id_int)
            if (current["stage"]!="working" or current["assignee_id"]!=uploader_id
                    or not current["assignee_active"] or rounds.boundary(conn,task_id_int)!=upload_round):
                raise AppError(409,"WORK_CHANGED","事项已变更，请先核对最新内容再上传证明")
        storage_key = db.save_upload_bytes(content, name)
        cur = conn.execute(
            """INSERT INTO files (storage_key, name, uploader_id, purpose, task_id, size, content_type, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id""",
            (storage_key, name, uploader_id, purpose, task_id_int, len(content), content_type or "", to_iso(now)),
        )
        file_id = int(cur.fetchone()["id"])
        if purpose=="proof" and upload_round:
            conn.execute("INSERT INTO proof_rounds(file_id,event_id) VALUES(?,?)",(file_id,upload_round))
    return {"file_id": file_id, "name": name, "size": len(content)}


def get_file_for_user(conn, user: dict, file_id: int) -> dict:
    row = conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
    if not row:
        raise AppError(404, "FILE_NOT_FOUND", "文件不存在")
    f = dict(row)
    if not _can_access_file(conn, user, f):
        raise AppError(403, "FORBIDDEN", "你没有权限访问该文件")
    path = db.stored_file_path(f["storage_key"])
    if not path:
        raise AppError(404, "FILE_NOT_FOUND", "文件已丢失")
    f["path"] = str(path)
    return f


def _can_access_file(conn, user: dict, f: dict) -> bool:
    if user["is_admin"]:
        return True
    if f["uploader_id"] == user["userid"] and not f.get("task_id"):
        return True
    task_ids: set[int] = set()
    if f.get("task_id"):
        task_ids.add(int(f["task_id"]))
    if f["purpose"] == "proof":
        rows = conn.execute(
            "SELECT DISTINCT e.task_id FROM event_files ef JOIN events e ON e.id = ef.event_id WHERE ef.file_id = ?",
            (f["id"],),
        ).fetchall()
        task_ids.update(r["task_id"] for r in rows)
    else:
        rows = conn.execute("SELECT id FROM tasks WHERE source_file_id = ?", (f["id"],)).fetchall()
        task_ids.update(r["id"] for r in rows)
    for tid in task_ids:
        task = _fetch_task_row(conn, tid)
        if task and can_view_task(conn, user, task):
            return True
    return False


def schedule_preview(conn,user,data):
    if not user["can_create"] or (data.get("task_id") and not user["is_admin"]):
        raise AppError(403,"FORBIDDEN","没有设置催报频率权限")
    task=None
    try:
        if data.get("task_id"):
            task=get_task_row_or_404(conn,int(data["task_id"]))
        type_id=task["type_id"] if task else int(data["type_id"])
        day=task["due_on"] if task else data.get("due_on")
        due=date.fromisoformat(day) if day else None
    except (ValueError,TypeError,KeyError):
        raise AppError(422,"VALIDATION_ERROR","请核对类型和截止日期")
    row=conn.execute("SELECT * FROM task_types WHERE id=?",(type_id,)).fetchone()
    if not row or (not task and not row["active"]):
        raise AppError(422,"VALIDATION_ERROR","事项类型不可用")
    base=validate_reminder(reminder_rule(dict(row)))
    now=now_bj()
    rule=schedules.effective(base,data.get("frequency"))
    if task:
        task=dict(task,schedule_start=to_iso(now),type_reminder_json=json.dumps(rule))
    return schedules.describe(rule,base,now,due,task,conn)


def change_frequency(conn,uid,tid,data,now=None):
    with db.tx(conn):
        now=now or now_bj()
        user=user_context(conn,uid)
        if not user or not user["is_admin"]:
            raise AppError(403,"FORBIDDEN","仅管理员可更正已派发事项")
        task=get_task_row_or_404(conn,tid)
        if task["stage"] in TERMINAL_STAGES or type(data.get("version")) is not int or task["version"]!=data["version"]:
            raise AppError(409,"STALE_TASK","事项已结束或发生变更，请刷新")
        note=data.get("note")
        if not isinstance(note,str) or not note.strip() or len(note)>1000 or "frequency" not in data:
            raise AppError(422,"VALIDATION_ERROR","请核对频率并填写更正原因")
        old=reminder_rule(task)
        base=reminder_rule(dict(conn.execute("SELECT * FROM task_types WHERE id=?",(task["type_id"],)).fetchone()))
        rule=schedules.effective(base,data["frequency"])
        source="本事项自定义" if data["frequency"] is not None else "更正时默认"
        if validate_reminder(old)==rule:
            raise AppError(422,"UNCHANGED","催报规则未变化")
        snapshot_task(conn,task,now)
        if not task.get("schedule_start"):
            schedules.upgrade(conn)
        schedules.freeze(conn,tid,rule,source,now)
        conn.execute("UPDATE tasks SET version=version+1 WHERE id=?",(tid,))
        conn.execute("""UPDATE notifications SET status='cancelled',last_error='frequency_changed',
            dedup_key=dedup_key || ':old:' || id WHERE task_id=? AND kind='remind_regular'
            AND status IN ('pending','failed')""",(tid,))
        line=f"{reminder_text(old)} → {reminder_text(rule)}（{source}，{to_iso(now)} 起生效）。原因：{note.strip()}"
        _insert_event(conn,tid,"frequency",uid,line,task["stage"],task["stage"],now)
        return {"version":task["version"]+1,"message":"已更新本事项催报频率"}
