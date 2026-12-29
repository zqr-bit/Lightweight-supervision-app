"""Dashboard data scope is independent of login and workflow permissions."""
import json

from .management import DIRECTORY
from . import config, workflow
from .trial import department_id


def scope(conn, user):
    if not user or not config.pilot_allowed(user["userid"]):
        return None
    if user["is_admin"]:
        return {"label": "全公司", "ids": None}
    if config.MDM_PILOTS is None:
        if (user.get("is_exec_all") and not user["exec_scopes"]) or workflow.org_settings(conn)["strategy_dept_id"] in user["dept_ids"]:
            return {"label": "全公司", "ids": None}
        managed = sorted(set(user["leader_dept_ids"] + user["exec_scopes"]))
        if managed:
            return {"label": "分管部门" if user["exec_scopes"] else "本部门", "ids": managed}
        return None

    # The stored identity must still match the weekly in-service directory.
    row = conn.execute(DIRECTORY + """SELECT s.employee_code, s.unit_code, a.value,
        COALESCE(p.tech,raw.unit_code) AS direct_unit
        FROM org_staff s JOIN md_staff raw ON raw.employee_code=s.employee_code
        LEFT JOIN md_pairs p ON p.stock=raw.unit_code LEFT JOIN app_settings a ON a.key='board_access_v1'
        WHERE s.wecom_id=? AND s.name=?""", (user["userid"], user["name"])).fetchone()
    if not row:
        return None
    settings = json.loads(row["value"] or "{}")
    employee = row["employee_code"]
    if [employee, user["userid"], user["name"]] in settings.get("leaders", []):
        return {"label": "全公司", "ids": None}
    units = conn.execute(DIRECTORY + """SELECT code,name,head_code,head_status,executive_code,executive_status
        FROM org_units WHERE lower(is_company)='n' AND
        (head_code=? OR executive_code=? OR code=?)""", (employee,employee,row["unit_code"])).fetchall()
    managed, supervised = set(), set()
    for unit in units:
        if unit["code"] == row["direct_unit"] == settings.get("strategy") and unit["name"] == "战略经营部":
            return {"label": "全公司", "ids": None}
        if unit["head_code"] == employee and unit["head_status"] == "matched":
            managed.add(department_id(unit["code"]))
        if unit["executive_code"] == employee and unit["executive_status"] == "matched":
            supervised.add(department_id(unit["code"]))
    if managed or supervised:
        return {"label": "分管部门" if supervised else "本部门", "ids": sorted(supervised | managed)}
    return None


def report(conn, access, day, dept, period, type_id=None):
    if not access or (dept is not None and access["ids"] is not None and dept not in access["ids"]):
        raise workflow.AppError(403, "FORBIDDEN", "无权查看此范围的经营看板")
    if period not in ("year", "all"):
        raise workflow.AppError(422, "INVALID_PERIOD", "请选择有效统计周期")
    data = workflow.compute_stats(conn, day, type_id=type_id, restrict_dept_ids=access["ids"],
        since=day.replace(month=1,day=1) if period == "year" else None, matrix=True)
    choices = data["by_dept"]
    if dept is not None:
        data = workflow.compute_stats(conn, day, dept_id=dept, type_id=type_id, restrict_dept_ids=access["ids"],
            since=day.replace(month=1,day=1) if period=="year" else None, matrix=True)
    if not data["by_type"]:
        data["by_type"] = [dict(workflow._acc_finalize(workflow._empty_acc()),
                                type_id=t["id"], name=t["name"])
                           for t in workflow.list_task_types(conn) if t["active"] and (not type_id or t["id"]==type_id)]
    return dict(scope_label=access["label"], totals=data["totals"], departments=data["by_dept"],
                groups=data["by_type"], choices=choices, selected=dept, selected_type=type_id, period=period,
                peak=max([1]+[d["expired"] for d in data["by_dept"]]), as_of=day.isoformat())
