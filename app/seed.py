"""本地演示数据（仅开发环境使用）。

seed_base  基础组织、模拟人员、角色、事项类型
seed_demo  在基础数据之上生成 34 项示例事项（含已销号、推进中、待审核、被退回、待转交等场景）
所有日期均相对“写入当天（北京时间）”生成，保证打开页面即可看到逾期 / 临期 / 待办。
"""

from __future__ import annotations

from datetime import timedelta

from . import config, db, workflow
from .timeutil import at, now_bj, today_bj

TODAY = None  # 在 seed_demo 中设置为今天，避免跨天时相对日期漂移

DEPARTMENTS = [
    (1, None, "金开新能", 0),
    (10, 1, "战略经营部", 1),
    (11, 1, "工程管理部", 2),
    (12, 1, "电力营销部", 3),
    (13, 1, "财务资产部", 4),
    (14, 1, "安全监察部", 5),
    (15, 1, "生产技术部", 6),
    (16, 1, "综合管理部", 7),
    (17, 1, "投资发展部", 8),
]

# userid, name, position, active
USERS = [
    ("zhangwei", "张伟", "平台管理员", 1),
    ("liuyang", "刘洋", "经营分析岗", 1),
    ("liqiang", "李强", "部门负责人", 1),
    ("wangfang", "王芳", "工程管理岗", 1),
    ("chenjie", "陈杰", "工程管理岗", 1),
    ("zhangqiang", "张志强", "工程管理岗", 1),  # 先按在职写入，生成演示数据后置为离职（演示转交清单）
    ("zhaomin", "赵敏", "部门负责人", 1),
    ("sunhao", "孙浩", "电力营销岗", 1),
    ("zhoulin", "周琳", "电力营销岗", 1),
    ("wuqiang", "吴强", "部门负责人", 1),
    ("zhengshuang", "郑爽", "财务资产岗", 1),
    ("xulei", "徐磊", "部门负责人", 1),
    ("heping", "何平", "安全监察岗", 1),
    ("malin", "马林", "部门负责人", 1),
    ("gaoyuan", "高远", "生产技术岗", 1),
    ("hanbing", "韩冰", "部门负责人", 1),
    ("linna", "林娜", "综合管理岗", 1),
    ("chenming", "陈明", "部门负责人", 1),
    ("zhoutao", "周涛", "投资发展岗", 1),
    ("fengjun", "冯军", "分管高管", 1),
    ("songtao", "宋涛", "分管高管", 1),
]

# userid, dept_id, is_leader
MEMBERSHIPS = [
    ("zhangwei", 10, 0), ("liuyang", 10, 0),
    ("liqiang", 11, 1), ("wangfang", 11, 0), ("chenjie", 11, 0), ("zhangqiang", 11, 0),
    ("zhaomin", 12, 1), ("sunhao", 12, 0), ("zhoulin", 12, 0),
    ("wuqiang", 13, 1), ("zhengshuang", 13, 0),
    ("xulei", 14, 1), ("heping", 14, 0),
    ("malin", 15, 1), ("gaoyuan", 15, 0),
    ("hanbing", 16, 1), ("linna", 16, 0),
    ("chenming", 17, 1), ("zhoutao", 17, 0),
    ("fengjun", 1, 0), ("songtao", 1, 0),
]

# userid, role, scope_dept_id（0=全公司）
# 权限按组织架构自动推导（见 workflow.user_context）：
# - 战略经营部（部门 10）除部门负责人外的成员 → 可建单派发（creator，无需配置）；
# - 高管部门（app_settings.exec_dept_id，演示数据为根部门 1，冯军/宋涛直属）成员 → 只读全公司；
# - 各部门负责人（memberships.is_leader=1）→ 指定经办人、确认进度、审核闭环；
# - 其余成员 → 经办人，由部门负责人指定。
# roles 表仅保留“督办管理员”（复核销号、更正/作废、配置；生产用 grant-admin 授予首位管理员）。
ROLES = [
    ("zhangwei", "admin", 0),
]

# app_settings 键值：战略经营部 dept_id=10；高管部门 dept_id=1（公司根部门，演示数据中冯军、宋涛直属）
SETTINGS = [
    ("strategy_dept_id", "10"),
    ("exec_dept_id", "1"),
]

TASK_TYPES = [
    ("周度", {"period": "weekly", "weekday": 1, "time": "09:00", "lead_days": 3, "overdue_every_days": 1}),
    ("月度", {"period": "monthly", "day": 1, "time": "09:00", "lead_days": 3, "overdue_every_days": 1}),
    ("年度专项", {"annual_followup": True, "period": "monthly", "day": 5, "time": "09:00", "lead_days": 7, "overdue_every_days": 3}),
    ("挂牌", {"period": "weekly", "weekday": 1, "time": "09:00", "lead_days": 5, "overdue_every_days": 1}),
]

SAMPLE_FILES = {
    "月度经营分析会第9期": "月度经营分析会纪要_2026年第9期.txt",
    "周度工作例会第24期": "周度工作例会纪要_2026年第24期.txt",
}


def seed_base(conn) -> None:
    with db.tx(conn):
        for dept_id, parent_id, name, sort in DEPARTMENTS:
            conn.execute(
                "INSERT OR IGNORE INTO departments (dept_id, parent_id, name, sort, active) VALUES (?, ?, ?, ?, 1)",
                (dept_id, parent_id, name, sort),
            )
        for userid, name, position, active in USERS:
            conn.execute(
                "INSERT OR IGNORE INTO users (userid, name, position, active) VALUES (?, ?, ?, ?)",
                (userid, name, position, active),
            )
        for userid, dept_id, is_leader in MEMBERSHIPS:
            conn.execute(
                "INSERT OR IGNORE INTO memberships (userid, dept_id, is_leader) VALUES (?, ?, ?)",
                (userid, dept_id, is_leader),
            )
        for userid, role, scope in ROLES:
            conn.execute(
                "INSERT OR IGNORE INTO roles (userid, role, scope_dept_id) VALUES (?, ?, ?)",
                (userid, role, scope),
            )
        for key, value in SETTINGS:
            conn.execute(
                "INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, ?)",
                (key, value),
            )
        import json
        for name, rule in TASK_TYPES:
            conn.execute(
                "INSERT OR IGNORE INTO task_types (name, reminder_json, active) VALUES (?, ?, 1)",
                (name, json.dumps(rule, ensure_ascii=False)),
            )


# ---------------------------------------------------------------------------
# 演示事项
# ---------------------------------------------------------------------------

def _seed_sample_files(conn, T) -> dict[str, int]:
    """写入两份示例纪要文件记录，返回 {来源标签: file_id}。"""
    out: dict[str, int] = {}
    upload_dt = at(T - timedelta(days=1), "17:30")
    for key, sample_name in SAMPLE_FILES.items():
        path = config.SAMPLES_DIR / sample_name
        if not path.exists():
            continue
        display = sample_name.replace("_", "").replace(".txt", ".txt")
        if key.startswith("月度"):
            display = "金开新能源股份有限公司月度经营分析会会议纪要（2026年第9期）.txt"
        else:
            display = "金开新能源股份有限公司周度工作例会会议纪要（2026年第24期）.txt"
        content = path.read_bytes()
        try:
            f = workflow.create_file(conn, "zhangwei", display, content, "minutes",
                                     content_type="text/plain", now=upload_dt)
            out[key] = f["file_id"]
        except workflow.AppError:
            pass
    return out


def _closed_task(conn, T, *, title, description, type_id, source, owner, helpers, assignee,
                 created, occurred, due, closed, report_note=None) -> int:
    """按标准闭环路径生成一项已销号事项（assign -> report -> confirm -> submit_close -> approve_dept -> approve_final）。"""
    def D(off):
        return T + timedelta(days=off)

    res = workflow.create_task(conn, "zhangwei", {
        "title": title, "description": description, "type_id": type_id, "source": source,
        "occurred_on": D(occurred).isoformat(), "due_on": D(due).isoformat(),
        "owner_dept_id": owner, "helper_dept_ids": helpers,
    }, now=at(D(created), "09:10"), notify=False)
    tid, version, reviewer = res["id"], res["version"], res["reviewer_id"]
    r = workflow.apply_action(conn, tid, reviewer, action="assign", version=version,
                              assignee_id=assignee, now=at(D(created + 1), "09:40"), notify=False)
    version = r["version"]
    r = workflow.apply_action(conn, tid, assignee, action="report", version=version,
                              note=report_note or f"{title}工作已启动，正按计划推进。",
                              now=at(D(created + 3), "14:30"), notify=False)
    version = r["version"]
    r = workflow.apply_action(conn, tid, reviewer, action="confirm_progress", version=version,
                              note="", now=at(D(created + 4), "16:10"), notify=False)
    version = r["version"]
    submit_dt = at(D(closed - 2), "15:20")
    f = workflow.create_file(
        conn, assignee, f"{title}完成说明.txt",
        f"{title}\n\n完成情况说明：已完成并经验收确认，特此说明。\n".encode("utf-8"),
        "proof", task_id=tid, content_type="text/plain", now=submit_dt,
    )
    r = workflow.apply_action(conn, tid, assignee, action="submit_close", version=version,
                              note=f"{title}已完成，申请闭环。", file_ids=[f["file_id"]],
                              now=submit_dt, notify=False)
    version = r["version"]
    r = workflow.apply_action(conn, tid, reviewer, action="approve_dept", version=version,
                              note="同意，提交战略经营部复核。", now=at(D(closed - 1), "10:20"), notify=False)
    version = r["version"]
    workflow.apply_action(conn, tid, "zhangwei", action="approve_final", version=version,
                          note="复核通过，予以销号。", now=at(D(closed), "11:05"), notify=False)
    return tid


def _active_task(conn, T, spec: dict, source_files: dict[str, int]) -> int:
    def D(off):
        return T + timedelta(days=off)

    res = workflow.create_task(conn, "zhangwei", {
        "title": spec["title"], "description": spec["description"], "type_id": spec["type_id"],
        "source": spec["source"], "source_file_id": source_files.get(spec["source"]),
        "occurred_on": D(spec["occurred"]).isoformat(), "due_on": D(spec["due"]).isoformat(),
        "owner_dept_id": spec["owner"], "helper_dept_ids": spec.get("helpers", []),
    }, now=at(D(spec["created"]), spec.get("created_time", "09:15")), notify=False)
    tid, version, reviewer = res["id"], res["version"], res["reviewer_id"]
    assignee = None
    for step in spec.get("script", []):
        actor = step["actor"]
        actor_id = reviewer if actor == "@reviewer" else (assignee if actor == "@assignee" else actor)
        now = at(D(step["day"]), step["time"])
        action = step["action"]
        kwargs: dict = {"note": step.get("note", "")}
        if action == "assign":
            assignee = step["assignee_id"]
            kwargs["assignee_id"] = assignee
        elif action == "submit_close":
            file_ids = []
            for fname, content in step.get("files", []):
                f = workflow.create_file(conn, assignee, fname, content.encode("utf-8"), "proof",
                                         task_id=tid, content_type="text/plain", now=now)
                file_ids.append(f["file_id"])
            kwargs["file_ids"] = file_ids
        r = workflow.apply_action(conn, tid, actor_id, action=action, version=version, notify=False, now=now, **kwargs)
        version = r["version"]
    return tid


def _assign(day, time, to):
    return {"day": day, "time": time, "actor": "@reviewer", "action": "assign", "assignee_id": to}


def _report(day, time, note, actor="@assignee"):
    return {"day": day, "time": time, "actor": actor, "action": "report", "note": note}


def _confirm(day, time, note="", actor="@reviewer"):
    return {"day": day, "time": time, "actor": actor, "action": "confirm_progress", "note": note}


def _reject(day, time, note, actor="@reviewer"):
    return {"day": day, "time": time, "actor": actor, "action": "reject", "note": note}


def _submit(day, time, note, files):
    return {"day": day, "time": time, "actor": "@assignee", "action": "submit_close", "note": note, "files": files}


def _approve_dept(day, time, note=""):
    return {"day": day, "time": time, "actor": "@reviewer", "action": "approve_dept", "note": note}


def seed_demo(conn) -> None:
    """写入演示数据；已有事项时跳过，避免重复。"""
    global TODAY
    if config.DB_BACKEND == "sqlite":
        conn.execute("PRAGMA foreign_keys = ON")
    existing = conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"]
    if existing:
        if conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"] == 0:
            seed_base(conn)
        return
    seed_base(conn)
    now = now_bj()
    T = now.date()
    TODAY = T
    source_files = _seed_sample_files(conn, T)

    # ---- 已销号事项（历史，用于统计；closed < 0 表示销号日在今天之前） ----
    closed_specs = [
        dict(title="完成 11 月电力交易结算单核对", description="对 11 月各场站电力交易结算单逐笔核对，差异事项与电网公司确认。",
             type_id=1, source="周度工作例会第23期", owner=12, helpers=[], assignee="zhoulin",
             created=-20, occurred=-21, due=-12, closed=-13, report_note="已完成 11 月各场站结算单初步核对，发现 2 笔差异正在确认。"),
        dict(title="完成 11 月安全生产月报填报", description="汇总各场站 11 月安全生产数据，完成月报编制与上报。",
             type_id=2, source="月度经营分析会第8期", owner=14, helpers=[], assignee="heping",
             created=-20, occurred=-22, due=-9, closed=-9, report_note="11 月安全生产月报已编制完成，正在走内部审签。"),
        dict(title="完成第三季度投资项目后评价", description="对三季度已投产项目开展投资后评价，形成后评价报告。",
             type_id=3, source="2026年度重点工作部署", owner=17, helpers=[13], assignee="zhoutao",
             created=-40, occurred=-42, due=-15, closed=-10, report_note="后评价报告初稿已完成，正在补充财务测算数据。"),
        dict(title="完成 10 月资金计划执行分析", description="分析 10 月资金计划执行情况，说明偏差原因。",
             type_id=2, source="月度经营分析会第7期", owner=13, helpers=[], assignee="zhengshuang",
             created=-42, occurred=-45, due=-32, closed=-33, report_note="10 月资金计划执行分析已形成初稿。"),
        dict(title="完成 11 月绿电交易组织", description="组织 11 月绿电交易申报与合同签订，确保交易电量落地。",
             type_id=2, source="月度经营分析会第8期", owner=12, helpers=[], assignee="sunhao",
             created=-22, occurred=-24, due=-8, closed=-10, report_note="11 月绿电交易已完成申报，合同正在归档。"),
        dict(title="完成秋季安全大检查总结", description="汇总秋季安全大检查发现问题及整改情况，形成总结报告。",
             type_id=2, source="月度经营分析会第8期", owner=14, helpers=[], assignee="heping",
             created=-35, occurred=-37, due=-20, closed=-20, report_note="秋季安全大检查总结已完成，整改台账已同步。"),
        dict(title="完成风机备品备件库存盘点", description="完成各风电场备品备件库存盘点，核对账实差异。",
             type_id=3, source="2026年度重点工作部署", owner=15, helpers=[13], assignee="gaoyuan",
             created=-30, occurred=-32, due=-11, closed=-14, report_note="备品备件库存盘点已完成，账实相符。"),
        dict(title="完成云岭风电项目水土保持验收", description="完成云岭风电项目水土保持设施验收并取得备案回执。",
             type_id=3, source="2026年度重点工作部署", owner=11, helpers=[14], assignee="wangfang",
             created=-25, occurred=-28, due=-6, closed=-6, report_note="水土保持验收已完成现场核查，等待备案回执。"),
        dict(title="完成综合管理系统等保测评整改", description="完成综合管理系统等级保护测评发现问题的整改并复测。",
             type_id=4, source="网络安全挂牌督办通知", owner=16, helpers=[], assignee="linna",
             created=-25, occurred=-27, due=-7, closed=-2, report_note="等保测评整改已完成 8 项，剩余 1 项正在复测。"),
        dict(title="完成华东区域项目档案移交", description="完成华东区域已投产项目档案整理并移交公司档案室。",
             type_id=2, source="月度经营分析会第8期", owner=11, helpers=[], assignee="chenjie",
             created=-18, occurred=-20, due=3, closed=-2, report_note="华东区域项目档案已完成整理并移交档案室。"),
        dict(title="完成 2026 年度供应商履约评价", description="组织完成 2026 年度供应商履约评价并形成评价结果。",
             type_id=2, source="月度经营分析会第8期", owner=16, helpers=[], assignee="linna",
             created=-24, occurred=-26, due=-14, closed=-14, report_note="供应商履约评价已完成，评价结果已公示。"),
    ]
    for s in closed_specs:
        _closed_task(conn, T, **s)

    # ---- 在办事项（覆盖各阶段与典型场景） ----
    active_specs = [
        dict(title="完成晴川一期光伏项目组件安装验收", description="对晴川一期光伏项目已安装组件进行到货及安装验收，形成验收记录。",
             type_id=2, source="月度经营分析会第9期", owner=11, helpers=[15], occurred=-15, due=4, created=-3,
             script=[]),
        dict(title="完成云岭风电项目升压站缺陷整改", description="完成升压站 3 处缺陷整改并通过现场复验，提交验收单申请闭环。",
             type_id=1, source="周度工作例会第24期", owner=11, helpers=[], occurred=-4, due=-1, created=-4,
             script=[
                 _assign(-4, "09:40", "wangfang"),
                 _report(-3, "14:30", "已完成升压站 3 处缺陷整改，正在整理验收资料。"),
                 _confirm(-2, "10:10", "进度属实，请抓紧提交闭环材料。"),
                 _submit(-1, "15:10", "已完成升压站全部缺陷整改并通过现场复验，申请闭环。", [
                     ("云岭风电升压站缺陷整改验收单.txt",
                      "云岭风电项目升压站缺陷整改验收单\n整改项：主变室通风、SVG 室接地、升压站消防\n复验结论：合格\n"),
                 ]),
             ]),
        dict(title="完成毕节火电项目锅炉设备交接验收", description="完成锅炉本体及附属设备交接清点，明确待整改问题。",
             type_id=2, source="月度经营分析会第9期", owner=11, helpers=[14], occurred=-15, due=2, created=-6,
             script=[
                 _assign(-6, "09:30", "chenjie"),
                 _report(-1, "16:20", "锅炉本体及附属设备已完成交接清点，发现 2 项待整改问题，已明确责任人和整改期限。"),
             ]),
        dict(title="完成北岭风电项目风机吊装专项方案报审", description="完成风机吊装专项方案编制并履行报审程序。",
             type_id=1, source="周度工作例会第24期", owner=11, helpers=[15], occurred=-4, due=1, created=-4,
             script=[
                 _assign(-4, "10:00", "wangfang"),
                 _report(-3, "15:00", "专项方案已编制完成，待安全监察部会签后报审。"),
                 _reject(-2, "11:20", "方案缺少吊装机械站位及地基承载力验算，请补充后重新提交。"),
             ]),
        dict(title="推进晴川一期光伏项目并网手续办理", description="完成并网申请材料提交并跟进电网公司答复，尽快取得并网批复。",
             type_id=4, source="重点项目挂牌督办通知", owner=11, helpers=[14], occurred=-12, due=-2, created=-12,
             script=[
                 _assign(-12, "09:30", "wangfang"),
                 _report(-8, "14:00", "已向电网公司提交并网申请材料，等待答复。"),
                 _confirm(-7, "09:50", "请持续跟进电网公司答复。"),
             ]),
        dict(title="组织冬季施工安全检查问题整改", description="对冬季施工安全检查发现的问题逐项整改，确保现场施工安全。",
             type_id=1, source="周度工作例会第24期", owner=11, helpers=[14], occurred=-4, due=3, created=-3,
             script=[_assign(-3, "09:30", "wangfang")]),
        dict(title="完成存量电站消缺闭环", description="完成存量电站遗留缺陷消缺并形成闭环记录。",
             type_id=2, source="月度经营分析会第9期", owner=11, helpers=[], occurred=-15, due=2, created=-5,
             script=[_assign(-5, "09:30", "zhangqiang")]),
        dict(title="完成 12 月绿电交易电量预测及申报", description="完成 12 月绿电交易电量预测，并按交易中心要求完成申报。",
             type_id=2, source="月度经营分析会第9期", owner=12, helpers=[14], occurred=-15, due=6, created=-2,
             script=[]),
        dict(title="完成分布式光伏项目电费结算对账", description="完成分布式光伏项目 11 月电费结算数据核对，差异事项与财务确认。",
             type_id=1, source="周度工作例会第24期", owner=12, helpers=[13], occurred=-4, due=2, created=-4,
             script=[
                 _assign(-4, "09:30", "sunhao"),
                 _report(-1, "15:40", "已完成 11 月电费结算数据核对，差异 2 笔已与财务资产部确认。"),
             ]),
        dict(title="跟进华东区域绿证交易客户签约", description="跟进华东区域绿证交易意向客户，推动合同签订。",
             type_id=4, source="绿证交易挂牌督办通知", owner=12, helpers=[], occurred=-10, due=5, created=-9,
             script=[
                 _assign(-9, "09:30", "zhoulin"),
                 _report(-5, "10:30", "已与 3 家意向客户完成洽谈，其中 2 家进入合同评审。"),
                 _confirm(-4, "09:40", "进展正常，请继续跟进签约。"),
             ]),
        dict(title="编制 2027 年电力营销工作计划", description="结合 2026 年营销完成情况，编制 2027 年电力营销工作计划。",
             type_id=3, source="2026年度重点工作部署", owner=12, helpers=[], occurred=-15, due=6, created=-3,
             script=[_assign(-3, "09:30", "sunhao")]),
        dict(title="完成 2026 年度资产盘点报告", description="完成本部及所属场站固定资产盘点，形成盘点报告。",
             type_id=3, source="2026年度重点工作部署", owner=13, helpers=[], occurred=-15, due=3, created=-10,
             script=[
                 _assign(-10, "09:30", "zhengshuang"),
                 _report(-7, "14:20", "已完成各场站及本部固定资产盘点，正在复核盘盈盘亏数据。"),
                 _confirm(-6, "10:00", "请尽快形成盘点报告并提交闭环。"),
                 _submit(-1, "16:00", "2026 年度资产盘点已完成，盘盈盘亏说明见附件，申请闭环。", [
                     ("2026年度资产盘点报告.txt", "2026 年度资产盘点报告\n盘点范围：本部及所属 12 座场站\n盘盈 3 项，盘亏 1 项，均已说明原因。\n"),
                 ]),
             ]),
        dict(title="完成 11 月资金计划执行分析", description="汇总 11 月资金计划执行数据，分析偏差原因并提出改进措施。",
             type_id=2, source="月度经营分析会第9期", owner=13, helpers=[], occurred=-15, due=-2, created=-12,
             script=[
                 _assign(-12, "09:40", "zhengshuang"),
                 _report(-8, "11:00", "已完成 11 月资金计划执行数据汇总及偏差分析。"),
                 _confirm(-7, "10:30", "请补充大额支出偏差说明后提交闭环。"),
                 _submit(-4, "15:00", "已补充大额支出偏差说明，提交 11 月资金计划执行分析报告，申请闭环。", [
                     ("11月资金计划执行分析报告.txt", "11 月资金计划执行分析报告\n资金计划执行率 96.8%\n大额支出偏差已逐项说明。\n"),
                 ]),
                 _approve_dept(-2, "16:00", "同意，提交战略经营部复核。"),
             ]),
        dict(title="编制 2027 年度全面预算草案", description="组织各部门编制 2027 年度全面预算草案并完成汇总平衡。",
             type_id=3, source="2026年度重点工作部署", owner=13, helpers=[], occurred=-15, due=10, created=-5,
             script=[_assign(-5, "09:30", "zhengshuang")]),
        dict(title="完成四季度安全生产专项检查整改", description="对四季度安全生产专项检查发现问题逐项整改并复核销项。",
             type_id=2, source="月度经营分析会第9期", owner=14, helpers=[], occurred=-15, due=4, created=-7,
             script=[
                 _assign(-7, "09:30", "heping"),
                 _report(-1, "15:10", "已完成 4 个场站检查，整改完成率 92%，剩余 2 项限期整改中。"),
             ]),
        dict(title="组织雨雪冰冻天气应急预案演练", description="组织开展雨雪冰冻天气应急预案演练并形成演练评估报告。",
             type_id=1, source="周度工作例会第24期", owner=14, helpers=[], occurred=-4, due=1, created=-3,
             script=[_assign(-3, "09:30", "heping")]),
        dict(title="完成风机可利用率提升专项分析", description="统计各风场风机可利用率，识别影响因素并提出提升措施。",
             type_id=3, source="2026年度重点工作部署", owner=15, helpers=[], occurred=-15, due=5, created=-8,
             script=[
                 _assign(-8, "09:30", "gaoyuan"),
                 _report(-2, "14:40", "已完成 12 座风场可利用率数据统计，初步识别 3 类影响因素。"),
             ]),
        dict(title="完成光伏逆变器技术改造方案评审", description="组织完成光伏逆变器技术改造方案内部评审并明确实施计划。",
             type_id=2, source="月度经营分析会第9期", owner=15, helpers=[], occurred=-15, due=-3, created=-12,
             script=[
                 _assign(-12, "09:30", "gaoyuan"),
                 _report(-7, "10:20", "已完成改造方案初稿，正在组织内部评审。"),
                 _confirm(-6, "11:00", "请尽快完成评审并落实整改。"),
             ]),
        dict(title="完成 2026 年度工作总结起草", description="起草公司 2026 年度工作总结，提炼亮点并明确 2027 年工作思路。",
             type_id=3, source="2026年度重点工作部署", owner=16, helpers=[], occurred=-15, due=9, created=-1,
             script=[]),
        dict(title="组织新员工安全生产教育培训", description="组织新入职员工开展安全生产教育培训并完成考核。",
             type_id=2, source="月度经营分析会第9期", owner=16, helpers=[14], occurred=-15, due=7, created=-6,
             script=[
                 _assign(-6, "09:30", "linna"),
                 _report(-3, "15:00", "已完成培训方案及课程安排，参训人员名单已确认。"),
                 _confirm(-2, "09:50", "按计划组织实施。"),
             ]),
        dict(title="完成张北储能项目投资收益测算", description="完成张北储能项目投资收益测算并提交测算报告。",
             type_id=2, source="月度经营分析会第9期", owner=17, helpers=[13], occurred=-15, due=7, created=-1,
             script=[]),
        dict(title="开展西北区域新能源项目前期踏勘", description="开展西北区域拟开发新能源项目现场踏勘，形成踏勘报告。",
             type_id=4, source="重点项目挂牌督办通知", owner=17, helpers=[], occurred=-10, due=4, created=-5,
             script=[_assign(-5, "09:30", "zhoutao")]),
        dict(title="完成晴川一期项目档案专项验收", description="完成晴川一期项目档案专项验收并按意见整改闭环。",
             type_id=3, source="2026年度重点工作部署", owner=11, helpers=[16], occurred=-20, due=6, created=-14,
             script=[
                 _assign(-14, "09:30", "chenjie"),
                 _report(-10, "14:00", "已完成项目前期、施工及竣工档案整理，具备专项验收条件。"),
                 _confirm(-9, "10:20", "请按验收意见完善后提交闭环。"),
                 _submit(-5, "15:30", "已按专项验收意见完成档案整改，申请闭环。", [
                     ("晴川一期项目档案验收意见.txt", "晴川一期项目档案专项验收意见\n验收结论：通过\n整改事项：已完成\n"),
                 ]),
                 _approve_dept(-4, "10:10", "同意，提交战略经营部复核。"),
             ]),
    ]
    for spec in active_specs:
        _active_task(conn, T, spec, source_files)

    # 张志强办完交接后离职：停用账号，其名下未完事项进入“转交清单”
    with db.tx(conn):
        conn.execute("UPDATE users SET active = 0 WHERE userid = 'zhangqiang'")

    # 生成一次当日提醒（周期/临期/逾期）并模拟发送，填充消息日志供配置页查看
    from . import jobs
    jobs.generate_reminders(conn, now)
    jobs.dispatch_pending(conn, now)
