"""Explicit additional approvals. The department or final approver retains the last decision."""
from . import workflow as wf

REQUESTS = ("add_sign", "countersign")


def candidates(conn, task, actor_id):
    blocked = {actor_id, task["assignee_id"], task["reviewer_id"], task["created_by"]}
    blocked.add(task.get("initial_approver"))
    helpers = set(wf.get_helper_dept_ids(conn, task["id"]))
    rows = conn.execute("""SELECT m.userid, m.dept_id, d.name AS dept_name, u.name
        FROM memberships m JOIN departments d ON d.dept_id=m.dept_id
        JOIN users u ON u.userid=m.userid
        WHERE m.is_leader=1 AND d.active=1 AND u.active=1
        ORDER BY d.sort,m.dept_id,m.userid""").fetchall()
    blocked.update(r["userid"] for r in rows if r["dept_id"] in helpers)
    eligible = {}
    for row in rows:
        uid = row["userid"]
        if uid in blocked or uid in eligible or row["dept_id"] == wf.ROOT_DEPT_ID:
            continue
        member = wf.user_context(conn, uid)
        if member and not member["is_exec"] and not member["is_admin"]:
            eligible[uid] = dict(row)
    return eligible


def participants(conn, tid):
    return [dict(r) for r in conn.execute("""SELECT s.*, u.name, d.name dept_name
        FROM task_signers s JOIN users u ON u.userid=s.userid
        JOIN departments d ON d.dept_id=s.dept_id WHERE task_id=? ORDER BY s.userid""", (tid,)).fetchall()]


def pending(conn, tid):
    return [r["userid"] for r in participants(conn, tid) if not r["approved"]]


def clear(conn, tid):
    conn.execute("DELETE FROM task_signers WHERE task_id=?", (tid,))
    conn.execute("""UPDATE notifications SET status='cancelled', last_error='round_ended'
        WHERE task_id=? AND kind IN ('sign_todo','sign_complete') AND status IN ('pending','failed')""", (tid,))


def act(conn, task, actor, action, version, payload, note, now, notify):
    uid, tid, stage = actor["userid"], task["id"], task["stage"]
    allowed = wf.allowed_actions(conn, actor, task)
    if action in REQUESTS:
        if not ({"approve_dept", "approve_final"} & set(allowed)):
            raise wf.AppError(403, "FORBIDDEN", "仅当前审核人可以发起签批")
    elif "sign" not in allowed:
        raise wf.AppError(403, "FORBIDDEN", "当前没有你的待签事项")
    if version != task["version"]:
        # 同轮会签人可以同时打开页面。期间有任何非签字事件，都必须重新核对。
        delta = task["version"] - version
        if action == "sign" and 0 < delta <= sum(s["approved"] for s in participants(conn, tid)):
            recent = conn.execute("SELECT action FROM events WHERE task_id=? ORDER BY id DESC LIMIT ?",
                                  (tid, delta)).fetchall()
            if len(recent) == delta and all(r["action"] == "sign" for r in recent):
                version = task["version"]
        if version != task["version"]:
            raise wf.AppError(409, "VERSION_CONFLICT", "签批进度已更新，请刷新后核对")
    recipients = []
    kind = "sign_todo"
    if action in REQUESTS:
        ids = payload.get("signer_ids")
        if (not isinstance(ids, list) or not ids or not all(isinstance(i,str) for i in ids)
                or len(set(ids)) != len(ids) or (action == "add_sign" and len(ids) != 1)
                or (action == "countersign" and len(ids) < 2)):
            raise wf.AppError(422, "INVALID_SIGNERS", "加签请选择一人，会签请选择至少两位不同的负责人")
        choices = candidates(conn, task, uid)
        previous = {r["userid"] for r in participants(conn,tid)}
        if not set(ids) <= choices.keys() or previous.intersection(ids):
            raise wf.AppError(422,"INVALID_SIGNERS","签批人不可重复，须为可选的在职负责人")
        reason = wf._clean_text(note,"签批要求",max_len=1000)
        for person in ids:
            conn.execute("""INSERT INTO task_signers(task_id,userid,dept_id,requested_by,mode)
                VALUES (?,?,?,?,?)""", (tid,person,choices[person]["dept_id"],uid,action))
        text = wf.ACTION_LABELS[action] + " · " + "、".join(choices[i]["name"] for i in ids) + " · " + reason
        recipients = ids
        conn.execute("""UPDATE notifications SET status='cancelled', last_error='waiting_for_signatures'
            WHERE task_id=? AND status IN ('pending','failed') AND
            kind IN ('dept_review_todo','final_review_todo','sign_complete','remind_regular')""",(tid,))
    else:
        text = wf._clean_text(note,"签批意见",required=False,max_len=1000) or "同意"
        conn.execute("UPDATE task_signers SET approved=1 WHERE task_id=? AND userid=?", (tid,uid))
        conn.execute("""UPDATE notifications SET status='cancelled',last_error='signed'
            WHERE task_id=? AND recipient_id=? AND status IN ('pending','failed')
            AND kind IN ('sign_todo','remind_regular','remind_upcoming','remind_overdue')""",(tid,uid))
        if not pending(conn,tid):
            recipients = [task["reviewer_id"]] if stage == "dept_review" else wf.final_reviewers(conn,task)
            kind = "sign_complete"
    conn.execute("UPDATE tasks SET version=version+1 WHERE id=?", (tid,))
    eid = wf._insert_event(conn,tid,action,uid,text,stage,stage,now)
    if notify:
        for recipient in recipients:
            link = wf.config.BASE_URL + f"/tasks/{tid}/review"
            message = ("签批已齐，请继续审核" if kind == "sign_complete" else text)
            wf.enqueue_notification(conn, task_id=tid, recipient_id=recipient, kind=kind,
                content=wf._msg(task,message,link),link=link,dedup_key=f"evt:{eid}:{kind}:{recipient}",now=now)
    return {"id":tid,"stage":stage,"version":version+1,"closed_at":None}


def unavailable(conn, task):
    result = []
    for part in participants(conn,task["id"]):
        if part["approved"]:
            continue
        u = wf.user_context(conn,part["userid"])
        if not u or task["id"] not in u["sign_task_ids"] or part["dept_id"] not in u["leader_dept_ids"]:
            result.append(part)
    return result


def end_unavailable(conn, task, actor, version, note, now, notify):
    tid, stage = task["id"],task["stage"]
    if not actor["is_admin"]:
        raise wf.AppError(403,"FORBIDDEN","仅管理员可处理失效签批")
    if task["version"] != version or stage not in ("dept_review","final_review"):
        raise wf.AppError(409,"VERSION_CONFLICT","事项已更新，请刷新后核对")
    missing = unavailable(conn,task)
    if not missing:
        raise wf.AppError(409,"SIGN_AVAILABLE","当前无失效签批，请刷新后核对")
    reason = wf._clean_text(note,"处理原因",max_len=500)
    for part in missing:
        args = (tid,part["userid"])
        conn.execute("DELETE FROM task_signers WHERE task_id=? AND userid=? AND approved=0",args)
        conn.execute("""UPDATE notifications SET status='cancelled',last_error='signer_unavailable'
            WHERE task_id=? AND recipient_id=? AND status IN ('pending','failed')
            AND (kind='sign_todo' OR kind LIKE 'remind_%')""",args)
    text = "终止失效签批：" + "、".join(m["name"] for m in missing) + "。" + reason
    eid = wf._insert_event(conn,tid,"end_unavailable_sign",actor["userid"],text,stage,stage,now)
    conn.execute("UPDATE tasks SET version=version+1 WHERE id=?",(tid,))
    if notify and not pending(conn,tid):
        recipients = wf.final_reviewers(conn,task) if stage=="final_review" else [task["reviewer_id"]]
        current = wf.get_task_row_or_404(conn,tid)
        for uid in recipients:
            u = wf.user_context(conn,uid)
            if u and set(wf.allowed_actions(conn,u,current)) & {"approve_dept","approve_final"}:
                link = wf.config.BASE_URL + f"/tasks/{tid}/review"
                wf.enqueue_notification(conn,task_id=tid,recipient_id=uid,kind="sign_complete",
                    content=wf._msg(task,"失效签批已终止，请核对意见后继续审核。",link),link=link,
                    dedup_key=f"evt:{eid}:sign_complete:{uid}",now=now)
    return {"id":tid,"stage":stage,"version":version+1,"closed_at":None}
