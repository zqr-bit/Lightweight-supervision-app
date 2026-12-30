"""Reconcile task ownership inside the same transaction as directory import."""
from . import workflow as wf, signatures

SYSTEM = "system:directory-sync"


def snapshot(conn):
    members = {}
    leaders = set()
    for r in conn.execute("""SELECT m.userid,m.dept_id,m.is_leader FROM memberships m
        JOIN users u ON m.userid=u.userid JOIN departments d ON d.dept_id=m.dept_id
        WHERE u.active=1 AND d.active=1""").fetchall():
        members.setdefault(r["userid"],set()).add(r["dept_id"])
        if r["is_leader"]:
            leaders.add((r["userid"],r["dept_id"]))
    cc = {d["dept_id"]:{m["userid"] for m in wf.helper_recipients(conn,d["dept_id"])}
          for d in conn.execute("SELECT DISTINCT dept_id FROM task_helpers").fetchall()}
    return members, leaders, cc


def reconcile(conn, previous, now):
    old, old_leads, old_cc = previous
    new, leads, _ = snapshot(conn)
    for uid, scopes in old.items():
        if scopes - new.get(uid,set()):
            conn.execute("DELETE FROM roles WHERE userid=?", (uid,))
            conn.execute("""UPDATE notifications SET status='cancelled',last_error='directory_changed'
                WHERE recipient_id=? AND status IN ('pending','failed')""",(uid,))
    _, _, cc = snapshot(conn)
    rows = conn.execute(wf._TASK_SELECT+" WHERE t.stage NOT IN ('closed','cancelled')").fetchall()
    exec_dept = wf.org_settings(conn)["exec_dept_id"]
    holds = {r["task_id"] for r in conn.execute("SELECT task_id FROM reviewer_holds").fetchall()}
    changed = 0
    for row in rows:
        task = dict(row)
        tid, dep, rev, worker = (task[k] for k in ("id","owner_dept_id","reviewer_id","assignee_id"))
        helpers = wf.get_helper_dept_ids(conn,tid)
        prev_cc = set().union(*(old_cc.get(h,set()) for h in helpers))
        next_cc = set().union(*(cc.get(h,set()) for h in helpers))
        invalid = worker and dep in old.get(worker,set()) and dep not in new.get(worker,set())
        moved = (rev,dep) in old_leads and (rev,dep) not in leads
        target = wf.resolve_reviewer(conn,dep) if moved or not task["reviewer_active"] else None
        change = target and target["userid"] != worker and (target["userid"] != rev or tid in holds)
        if change:
            incoming = target["userid"]
            if (not wf.final_reviewers(conn,dict(task, reviewer_id=incoming))
                    or any(s["userid"] == incoming for s in signatures.participants(conn,tid))):
                change = False
        lost = moved and not change and not (target and target["userid"] == rev)
        signs = signatures.participants(conn,tid)
        stale = any(not x["approved"] and ((x["userid"],x["dept_id"]) not in leads or x["userid"] in next_cc
                    or exec_dept in new.get(x["userid"],set())) for x in signs)
        missing = (task["stage"] == "pending_assign" and not wf.waiting_department(task)
                   and any(dep in deps and uid != rev for uid,deps in old.items())
                   and not wf.assignee_candidates(conn, dep, target["userid"] if change else rev))
        if not (invalid or change or lost or stale or missing or prev_cc != next_cc):
            continue
        conn.execute("""INSERT INTO users (userid,name,position,active) VALUES (?,'通讯录同步','系统',0)
            ON CONFLICT DO NOTHING""",(SYSTEM,))
        wf.snapshot_task(conn, task, now)
        flags = []
        if missing:
            flags.append("暂无可指定经办人，请补充人员或更换主办部门")
        if invalid:
            flags.append("经办人调岗或停用，待管理员转交")
        if change:
            conn.execute("UPDATE tasks SET reviewer_id=? WHERE id=?", (target["userid"],tid))
            conn.execute("DELETE FROM reviewer_holds WHERE task_id=?", (tid,))
            flags.append("审核人调整为" + target["name"])
        if lost:
            conn.execute("INSERT INTO reviewer_holds(task_id) VALUES (?) ON CONFLICT DO NOTHING",(tid,))
            flags.append("原负责人已变更，待管理员指定审核人")
        if change or lost:
            conn.execute("""UPDATE notifications SET status='cancelled',last_error='reviewer_changed'
                WHERE task_id=? AND recipient_id=? AND status IN ('pending','failed')""",(tid,rev))
        if prev_cc != next_cc:
            flags.append("协办知会人已调整")
            for uid in prev_cc-next_cc:
                conn.execute("""UPDATE notifications SET status='cancelled',last_error='helper_changed'
                    WHERE task_id=? AND recipient_id=? AND kind='helper_notice' AND status IN ('pending','failed')""",(tid,uid))
        stage = task["stage"]
        rollback = bool(signs and (stale or invalid))
        new_stage = "working" if rollback else stage
        if rollback or change or lost or missing or invalid:
            conn.execute("""UPDATE notifications SET status='cancelled',last_error='directory_changed'
                WHERE task_id=? AND kind='remind_regular' AND status IN ('pending','failed')""",(tid,))
        if rollback:
            signatures.clear(conn,tid)
            flags.append("签批人员或责任人变动，请核对后重新提报")
        conn.execute("UPDATE tasks SET version=version+1,stage=? WHERE id=?", (new_stage,tid))
        action = "reject" if rollback else "directory_change"
        text = "；".join(flags)
        eid = wf._insert_event(conn,tid,action,SYSTEM,text,stage,new_stage,now)
        wf.notify_helpers(conn,tid,next_cc-prev_cc,eid,now)
        current = wf.get_task_row_or_404(conn,tid)
        recipients = set(wf.list_active_admins(conn)) if invalid or lost or missing else set()
        if change:
            recipients.add(target["userid"])
        if rollback and current["assignee_active"]:
            recipients.add(worker)
        for uid in recipients:
            link = wf.config.BASE_URL + f"/tasks/{tid}#action"
            wf.enqueue_notification(conn,task_id=tid,recipient_id=uid,kind="directory_change",
                content=wf._msg(current,text,link),link=link,dedup_key=f"evt:{eid}:directory:{uid}",now=now)
        changed += 1
    return {"reconciled":changed, "active_admins":len(wf.list_active_admins(conn))}
