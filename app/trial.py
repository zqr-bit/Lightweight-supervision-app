"""Read-only directory routing and disposable, silent pilot workflow."""
from collections import Counter
from contextlib import closing
from hashlib import sha256

from .management import DIRECTORY
from . import db, workflow
from .workflow import AppError


def key(value):
    return sha256(value.encode()).hexdigest()[:20]


def department_id(code):
    return int(code) if code.isdecimal() and str(int(code)) == code and 1 < int(code) < 2**52 else (
            2**52 + int(key(code)[:13],16))


def catalog(conn):
    # One statement sees one weekly publication, including staff and heads.
    rows = conn.execute(DIRECTORY + """SELECT d.code,d.name,p.name AS parent,h.employee_code AS head,
        h.name AS reviewer,s.employee_code AS worker,s.name AS employee,s.is_shared
        FROM org_units d LEFT JOIN org_units p ON p.code=d.parent_code
        LEFT JOIN org_staff h ON d.head_status='matched' AND h.employee_code=d.head_code
        JOIN org_staff s ON s.unit_code=d.code
        WHERE lower(d.is_company)='n' ORDER BY d.name,d.code,s.name,s.employee_code""").fetchall()
    labels = Counter({r["code"]:r["name"] for r in rows}.values())
    groups, reviewers = {}, {}
    for r in rows:
        code, name = r["code"], r["name"]
        did = department_id(code)
        if did not in groups:
            if labels[name] > 1:
                name += f"（{r['parent'] or ''} · {code}）"
            groups[did] = dict(dept_id=did, name=name, sort=len(groups))
            reviewers[str(did)] = dict(userid=key(r["head"]), name=r["reviewer"],
                source_label="中台部门负责人", members=[], has_assignees=False) if r["head"] else None
        rv = reviewers[str(did)]
        if rv and r["worker"]:
            member = dict(id=key(r["worker"]), name=r["employee"])
            if code in ("100005", "200005"):
                section = "财务共享中心" if r["is_shared"] else "本部"
                rv.setdefault("sections", {"本部": 0, "财务共享中心": 0})[section] += 1
                member["section"] = section
            if r["worker"] == r["head"]:
                continue
            rv["members"].append(member)
            rv["has_assignees"] = True
    for rv in reviewers.values():
        if rv:
            names = Counter(m["name"] for m in rv["members"])
            for m in rv["members"]:
                if names[m["name"]] > 1:
                    m["name"] += " · " + m["id"][-5:]
    return list(groups.values()), reviewers


def run(conn, items):
    if not isinstance(items, list) or not 1 <= len(items) <= workflow.MAX_BATCH_TASKS:
        raise AppError(422, "INVALID_TRIAL", "请核对试跑条数")
    depts, reviewers = catalog(conn)
    types = {t["id"]:t["name"] for t in workflow.list_task_types(conn) if t["active"]}
    results = []
    for i, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise AppError(422, "INVALID_TRIAL", "请核对事项内容")
        owner, helpers = item.get("owner_dept_id"), item.get("helper_dept_ids", [])
        if not isinstance(helpers, list) or any(type(d) != int for d in [owner,*helpers]):
            raise AppError(422, "INVALID_TRIAL", "请核对主协办部门")
        ids = [owner,*helpers]
        heads = [reviewers.get(str(d)) for d in ids]
        if (not all(heads) or len(set(ids)) != len(ids)
                or item.get("heads") != [h["userid"] for h in heads]):
            raise AppError(409, "HEAD_CHANGED", f"第 {i} 条部门或负责人无效，请刷新名册后重新核对")
        worker = next((m for m in heads[0]["members"] if m["id"] == item.get("worker")), None)
        if not worker:
            raise AppError(409, "WORKER_CHANGED", f"第 {i} 条请重新选择主办部门在职经办人")
        if type(item.get("type_id")) != int or item["type_id"] not in types:
            raise AppError(422, "INVALID_TRIAL", "请选择有效事项类型")
        with closing(db.Rehearsal()) as tmp:
            results.append(_simulate(tmp, depts, ids, heads, worker, item, types[item["type_id"]]))
    return dict(trial=True, sent=0, results=results)


def _simulate(tmp, depts, ids, heads, worker, item, typename):
    tmp.executemany("INSERT INTO departments(dept_id,name,sort) VALUES(?,?,?)",
                    [(d["dept_id"],d["name"],d["sort"]) for d in depts])
    tmp.execute("INSERT INTO task_types(id,name) VALUES(?,?)", (item["type_id"],typename))
    tmp.execute("INSERT INTO users(userid,name) VALUES('strategy','模拟复核岗')")
    tmp.execute("INSERT INTO roles(userid,role) VALUES('strategy','admin')")
    for did, head in zip(ids, heads):
        tmp.execute("INSERT OR IGNORE INTO users(userid,name) VALUES(?,?)",(head["userid"],head["name"]))
        tmp.execute("INSERT INTO memberships VALUES(?,?,1)",(head["userid"],did))
    uid, leader = worker["id"], heads[0]["userid"]
    tmp.execute("INSERT OR IGNORE INTO users(userid,name) VALUES(?,?)",(uid,worker["name"]))
    tmp.execute("INSERT INTO memberships VALUES(?,?,0)",(uid,ids[0]))
    data = dict(item, source_file_id=None)
    tid = workflow.create_task(tmp,"strategy",data,notify=False)["id"]

    if workflow.get_helper_dept_ids(tmp, tid) != sorted(ids[1:]):
        raise RuntimeError("协办部门不一致")
    for did, head in zip(ids[1:], heads[1:]):
        recipients = workflow.helper_recipients(tmp, did)
        if [r["userid"] for r in recipients] != [head["userid"]]:
            raise RuntimeError("协办知会对象不一致")

    def step(actor, action, **kwargs):
        version = workflow.get_task_row_or_404(tmp,tid)["version"]
        workflow.apply_action(tmp,tid,actor,action=action,version=version,notify=False,**kwargs)

    step(leader,"assign",assignee_id=uid)
    step(uid,"report",note="试跑阶段进展")
    step(leader,"confirm_progress",note="试跑进展确认")
    fid = tmp.execute("""INSERT INTO files(storage_key,name,uploader_id,purpose,task_id,size,created_at)
        VALUES('trial','试跑证明.txt',?,'proof',?,10,CURRENT_TIMESTAMP)""",(uid,tid)).lastrowid
    step(uid,"submit_close",note="试跑完成",file_ids=[fid])
    step(leader,"approve_dept",note="试跑部门审核")
    step("strategy","approve_final",note="试跑战略复核")
    events = tmp.execute("SELECT action,actor_id FROM events WHERE task_id=? ORDER BY id", (tid,))
    path = [(row["action"], row["actor_id"]) for row in events]
    expected = [("create", "strategy"), ("assign", leader), ("report", uid),
                ("confirm_progress", leader), ("submit_close", uid),
                ("approve_dept", leader), ("approve_final", "strategy")]
    if (path != expected or workflow.get_task_row_or_404(tmp,tid)["stage"] != "closed"
            or tmp.execute("SELECT 1 FROM notifications").fetchone()):
        raise RuntimeError("试跑未通过")
    return dict(stage="closed", actions=[a for a, _ in path], reviewer=heads[0]["name"], worker=worker["name"],
                helpers=[h["name"] for h in heads[1:]])
