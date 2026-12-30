"""定时任务入口（由系统计划任务每 5 分钟调用一次，避免多 Web 进程重复发消息）。

    python -m app.jobs reminders [--now 2026-12-25T09:00:00+08:00]   # 生成到期/逾期提醒 + 发送待发消息
    python -m app.jobs sync-org                                     # 同步企业微信通讯录（待联调）

类型默认值在 task_types.reminder_json，派发后使用 task_schedules.rule_json：
    {"period":"weekly","weekday":1,"time":"09:00","lead_days":3,"overdue_every_days":1}
    period 可选 weekly / monthly / quarterly / yearly / deadline / interval

去重键（notifications.dedup_key）：
    evt:{event_id}:{kind}:{recipient}                     流程动作触发的消息
    rem:{task_id}:regular:{YYYYMMDDHHMM}:{recipient}      周期提醒（按计划时间）
    rem:{task_id}:upcoming:{recipient}:{due_on}           临期预警（提前 lead_days 天）
    rem:{task_id}:overdue:{recipient}:{slot_date}         逾期提醒（按 overdue_every_days 间隔）
    变更办理轮次后，新预警在 task_id 后增加 :round:{event_id}，区分同截止日的不同项目。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta

from . import schedules, config, db, rounds, signatures, wecom, workflow
from .timeutil import TZ, at, now_bj, parse_iso, to_iso

SYSTEM_ACTOR = "system"


def _parse_now(text: str | None) -> datetime:
    if not text:
        return now_bj()
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


# ---------------------------------------------------------------------------
# 提醒计划
# ---------------------------------------------------------------------------

def _latest_slot(rule: dict, created_at: datetime, now: datetime) -> datetime | None:
    return schedules.slot(rule, created_at, now)


def _current_slot(conn, task, rule, now):
    start=schedules.anchor(task)
    if rule.get("annual_followup") and rule["period"]!="deadline" and schedules.report_stage(task):
        slot=schedules.cycle_slot(rule,task,now)
    else:
        slot=_latest_slot(rule,start,now)
    if not slot or _confirmation_covered(conn,task,slot,now):
        return None
    if task["stage"]=="pending_assign" and not workflow.waiting_department(task) and not workflow.assignee_candidates(conn,task["owner_dept_id"],task["reviewer_id"]):
        return None
    if now.date()>date.fromisoformat(task["due_on"]):
        return None
    if schedules.period(rule,slot.date(),start)!=schedules.period(rule,now.date(),start):
        return None
    if workflow.monthly_confirmed(conn,task,now.date()):
        return None
    return slot


def _regular_plan(conn,task,rule,now,slot,rid):
    tid=task["id"]
    if workflow.is_annual(task) and schedules.report_stage(task):
        plan=schedules.report_plan(conn,task,rule,slot,rid)
        if not plan or plan[0]>now:
            return None
        when,key,actual,purpose,follow=plan
        if purpose.startswith("return:"):
            actual+="（退回补报）"
        return _monthly_line(conn,task,rid,actual,follow),key
    line="事项正在签批，请及时处理。" if task["sign_pending"] else _regular_line(task)
    return line,f"rem:{tid}:regular:{slot:%Y%m%d%H%M}:{rid}"


def _regular_recipients(task: dict, admin_ids: list[str]) -> list[str]:
    stage = task["stage"]
    if stage == "pending_assign":
        return [task["reviewer_id"]]
    if stage == "working":
        return workflow.unique_nonempty([task["assignee_id"], task["reviewer_id"]])
    if stage in ("progress_review", "dept_review"):
        return [task["reviewer_id"]]
    if stage == "final_review":
        return list(admin_ids)
    return []


def _regular_line(task: dict) -> str:
    stage = task["stage"]
    if stage == "pending_assign":
        return "请综合办公室指定经办部门。" if workflow.waiting_department(task) else "请尽快指定经办人，推进事项落实。"
    if stage == "working":
        return "请按期填报工作进展。"
    if stage == "progress_review":
        return "经办人已填报进度，待您确认，请及时处理。"
    if stage == "dept_review":
        return "经办人已提交闭环申请，待您审核，请及时处理。"
    if stage == "final_review":
        return "部门审核已通过，待战略经营部复核销号，请及时处理。"
    return "请按期办理。"


def _reminder_content(task: dict, line: str, link: str) -> str:
    return workflow._msg(task, line, link)


def _confirmation_covered(conn, task, slot, now):
    """Coalesce a progress review request with its current reminder, not the next slot."""
    if task["stage"] != "progress_review" or not slot:
        return False
    if workflow.is_annual(task) and schedules.report_stage(task):
        return False  # report_plan accounts for the actual confirmation notice time.
    # The morning delivery and scheduled scan can arrive in either order on the same day.
    slot = slot.replace(hour=0,minute=0,second=0,microsecond=0)
    report = conn.execute("SELECT MAX(id) AS eid FROM events WHERE task_id=? AND action='report'",
                          (task["id"],)).fetchone()
    if not report["eid"]:
        return False
    # Include the event in the key so a rejected and resubmitted report starts a new round.
    notice = conn.execute("""SELECT n.id FROM notifications n JOIN events e ON e.task_id=n.task_id
        AND n.dedup_key='evt:' || e.id || ':' || n.kind || ':' || n.recipient_id
        WHERE n.task_id=? AND n.recipient_id=? AND e.id>=?
        AND n.kind IN ('progress_todo','reviewer_reassigned')
        AND (n.status IN ('pending','failed') OR (n.status='sent' AND COALESCE(n.sent_at,n.created_at)>=?))
        LIMIT 1""",(task["id"],task["reviewer_id"],report["eid"],to_iso(slot))).fetchone()
    return bool(notice)


def _monthly_line(conn, task, rid, month, follow):
    prefix = "再次提醒 · " if follow else ""
    if task["stage"] == "progress_review":
        report = conn.execute("""SELECT created_at FROM events WHERE task_id=? AND id>?
            AND actor_id=? AND action='report' ORDER BY id DESC LIMIT 1""",
            (task["id"],rounds.boundary(conn,task["id"]),task["assignee_id"])).fetchone()
        if not report:
            return prefix + "阶段报告待您确认。"
        submitted = report["created_at"][:10]
        original=schedules.report_label(conn,task,workflow.reminder_rule(task))
        return f"{prefix}{original} 阶段报告待您确认（提交于 {submitted}）。"
    text = "请督促经办人提交阶段报告" if rid == task["reviewer_id"] else "请填报阶段进展、存在问题和下一步计划"
    return f"{prefix}{month} {text}。"


def _rule(task):
    try:
        return workflow.validate_reminder(workflow.reminder_rule(task))
    except workflow.AppError:
        return dict(workflow.DEFAULT_REMINDER)


def _alerts(conn, task, rule, now, admins, waiting):
    """Recompute the current deadline slot and recipients both at scan and at delivery."""
    due = date.fromisoformat(task["due_on"])
    today = now.date()
    t = rule.get("time", "09:00")
    if today <= due:
        lead = int(rule.get("lead_days", 3) or 0)
        if now < at(due - timedelta(days=lead), t):
            return {}
        days = (due - today).days
        when = "今天到期" if days == 0 else f"将于 {due} 到期（剩余 {days} 天）"
        kind, slot = "upcoming", due
        line = f"【临期预警】{when}，请抓紧办理。"
    else:
        every = max(1, int(rule.get("overdue_every_days", 1) or 1))
        elapsed = (today - due).days
        n = (elapsed - int(now < at(today, t))) // every
        if n < 1:
            return {}
        kind, slot = "overdue", due + timedelta(days=n * every)
        line = f"【逾期提醒】已逾期 {elapsed} 天（截止 {due}），请查看当前办理进度。"

    targets = list(admins) if task["stage"] == "final_review" else []
    if task["stage"] != "pending_assign" and task["assignee_active"]:
        targets.append(task["assignee_id"])
    if task["reviewer_active"]:
        targets.append(task["reviewer_id"])
    tid = task["id"]
    current = rounds.current(conn, tid)
    prefix = f"rem:{tid}"
    legacy = set()
    if current:
        # Pre-upgrade alerts queued in this same round must retain delivery and retry state.
        legacy = {row["dedup_key"] for row in conn.execute("""SELECT dedup_key FROM notifications
            WHERE task_id=? AND kind=? AND created_at>=? AND status IN ('pending','failed','sent')
            AND dedup_key LIKE ?""", (tid,"remind_"+kind,current["changed_at"],f"{prefix}:{kind}:%"))}
    alerts = {}
    for rid in workflow.unique_nonempty(targets + waiting):
        suffix = f":{kind}:{rid}:{slot}"
        key = prefix + suffix
        if current and key not in legacy:
            key = f"{prefix}:round:{current['event_id']}{suffix}"
        alerts[rid] = ("remind_"+kind, line, key)
    return alerts


def generate_reminders(conn, now: datetime | None = None) -> dict:
    """扫描未销号事项，按类型规则生成待发提醒（INSERT OR IGNORE 去重）。返回新增条数。"""
    now = now or now_bj()
    created = 0
    with db.tx(conn):
        admin_ids = workflow.list_active_admins(conn)
        rows = conn.execute(workflow._TASK_SELECT + " WHERE t.stage NOT IN ('closed', 'cancelled') ORDER BY t.id").fetchall()
        for r in rows:
            task = dict(r)
            rule = _rule(task)
            tid = task["id"]
            last_event = workflow._last_events_map(conn, [tid]).get(tid)
            waiting = signatures.pending(conn,tid) if task["sign_pending"] else []
            recipients = [uid for uid in admin_ids if workflow.independent(task,uid)]

            def add(recipient: str, kind: str, line: str, dedup_key: str) -> None:
                nonlocal created
                if (recipient == task["reviewer_id"] and not task["reviewer_active"]) or (
                        recipient == task["assignee_id"] and not task["assignee_active"]):
                    return
                link = workflow.notification_link(conn, task, recipient, kind, last_event)
                content = _reminder_content(task, line, link)
                ok = workflow.enqueue_notification(
                    conn, task_id=tid, recipient_id=recipient, kind=kind,
                    content=content, link=link, dedup_key=dedup_key, now=now,
                )
                if ok:
                    created += 1

            slot=_current_slot(conn,task,rule,now)
            if slot:
                for rid in waiting or _regular_recipients(task,recipients):
                    plan=_regular_plan(conn,task,rule,now,slot,rid)
                    if plan:
                        add(rid,"remind_regular",*plan)

            for rid, alert in _alerts(conn,task,rule,now,recipients,waiting).items():
                add(rid, *alert)
    return {"planned": created, "scanned": len(rows)}


# ---------------------------------------------------------------------------
# 发送待发消息（含失败重试）
# ---------------------------------------------------------------------------

def _mock_send(conn, notification: dict, now: datetime) -> None:
    """本地模拟发送：写入 data/message_log.jsonl（仅开发环境）。"""
    u = conn.execute("SELECT name FROM users WHERE userid = ?", (notification["recipient_id"],)).fetchone()
    record = {
        "sent_at": to_iso(now),
        "userid": notification["recipient_id"],
        "name": u["name"] if u else "",
        "kind": notification["kind"],
        "task_id": notification["task_id"],
        "content": notification["content"],
        "link": notification["link"],
        "simulated": True,
    }
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(config.MESSAGE_LOG_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _current_reminder(conn, n, task, now):
    rid = n["recipient_id"]
    admins = [uid for uid in workflow.list_active_admins(conn) if workflow.independent(task,uid)]
    expected = signatures.pending(conn,task["id"]) if task["sign_pending"] else _regular_recipients(task,admins)
    if rid not in expected or (rid == task["reviewer_id"] and not task["reviewer_active"]) or (
            rid == task["assignee_id"] and not task["assignee_active"]):
        return False
    if task["stage"] == "pending_assign" and not workflow.waiting_department(task) and not workflow.assignee_candidates(conn,task["owner_dept_id"],task["reviewer_id"]):
        return False
    key = n["dedup_key"] or ""
    if not key.startswith("rem:"):
        return True
    rule=_rule(task)
    slot=_current_slot(conn,task,rule,now)
    if not slot:
        return False
    plan=_regular_plan(conn,task,rule,now,slot,rid)
    return bool(plan and key==plan[1])


def _refresh_reminder(conn, n, task, now):
    rid = n["recipient_id"]
    if n["kind"] == "remind_regular":
        if not _current_reminder(conn,n,task,now):
            return False
        if not n["dedup_key"].startswith("rem:"):
            return True
        rule=_rule(task)
        line,_=_regular_plan(conn,task,rule,now,_current_slot(conn,task,rule,now),rid)
    elif n["kind"] in ("remind_upcoming","remind_overdue"):
        waiting = signatures.pending(conn,task["id"]) if task["sign_pending"] else []
        admins = workflow.final_reviewers(conn,task) if task["stage"] == "final_review" else []
        alert = _alerts(conn,task,_rule(task),now,admins,waiting).get(rid)
        if not alert or n["kind"] != alert[0] or n["dedup_key"] != alert[2]:
            return False
        line = alert[1]
    else:
        return True
    # Delivery may occur days after queueing. Refresh remaining days, title and stage link.
    link = workflow.notification_link(conn,task,rid,n["kind"])
    return _refresh_content(conn,n,task,line,link)


def _refresh_content(conn,n,task,line,link):
    content = workflow._msg(task,line,link)
    if (content,link) != (n["content"],n["link"]):
        conn.execute("UPDATE notifications SET content=?,link=? WHERE id=?", (content,link,n["id"]))
        n.update(content=content,link=link)
    return True


def _refresh_event(conn, n, task):
    """Match unsent action messages to the current recipient, stage and task."""
    kind, rid, tid = n["kind"], n["recipient_id"], task["id"]
    if kind == "manual_nudge":
        return (n["dedup_key"].startswith(f"nudge:{tid}:{task['version']}:")
                and not workflow.nudge_unavailable(conn, task, rid))
    if kind in ("sign_todo","sign_complete","final_review_todo","dept_review_todo","progress_todo","reviewer_reassigned"):
        user = workflow.user_context(conn,rid)
        actions = set(workflow.allowed_actions(conn,user,task)) if user else set()
        if kind == "reviewer_reassigned":
            if task["stage"] in ("working","pending_assign"):
                return rid==task["reviewer_id"] and bool(task["reviewer_active"])
            return rid==task["reviewer_id"] and bool(actions & {"approve_dept","confirm_progress"})
        expected = {"sign_todo":{"sign"}, "sign_complete":{"approve_dept","approve_final"},
                    "final_review_todo":{"approve_final"}, "dept_review_todo":{"approve_dept"},
                    "progress_todo":{"confirm_progress"}}
        return bool(actions & expected[kind])
    if kind in ("rejected","progress_confirmed"):
        if task["stage"]!="working" or rid!=task["assignee_id"] or not task["assignee_active"]:
            return False
        # Old queues may predate cancellation on restart. Require the originating event
        # to still be the latest business event in this work round.
        event = workflow._last_meaningful_events_map(conn,[tid]).get(tid)
        action = "reject" if kind=="rejected" else "confirm_progress"
        if (not event or event["action"]!=action or
                n["dedup_key"]!=f"evt:{event['id']}:{kind}:{rid}"):
            return False
        line = workflow.feedback_line(action,event["actor_name"],event["note"],event["from_stage"])
        link = workflow.notification_link(conn,task,rid,kind)
        return _refresh_content(conn,n,task,line,link)
    if kind not in ("assign_todo","assigned","task_amended","helper_notice"):
        return True
    if task["stage"] in workflow.TERMINAL_STAGES:
        return False
    if kind == "helper_notice":
        if rid == task["reviewer_id"] or not any(
                m["userid"] == rid for dep in workflow.get_helper_dept_ids(conn,tid)
                for m in workflow.helper_recipients(conn,dep)):
            return False
        link = workflow.notification_link(conn,task,rid,kind)
        return _refresh_content(conn,n,task,"【协办知会】仅供知悉，无需办理或回复。",link)

    # A change-of-role notice has a different purpose from a current assignee's task.
    key = n["dedup_key"] or ""
    if kind == "task_amended" and key.endswith((":old",":old_assignee")):
        worker = key.endswith(":old_assignee")
        if rid == task["assignee_id" if worker else "reviewer_id"]:
            return False
        line = ("该事项经办人已调整，您不再担任经办人。" if worker else
                "事项主办部门或审核人已调整，您不再担任该事项审核人。")
        return _refresh_content(conn,n,task,line,workflow.notification_fallback_link(conn,task,rid))

    reviewer = rid == task["reviewer_id"] and task["reviewer_active"]
    worker = rid == task["assignee_id"] and task["assignee_active"]
    if not (reviewer or worker):
        return False
    actionable = None
    if reviewer and task["stage"] == "pending_assign":
        actionable = "assign_todo"
    elif worker and task["stage"] == "working":
        actionable = "assigned"
    if kind != "task_amended" and kind != actionable:
        return False

    # Prefer the actual assignment even during retry backoff. Only the latest correction
    # survives when there is no assignment left. Never touch sent or historical rows.
    rows = conn.execute("""SELECT * FROM notifications WHERE task_id=? AND recipient_id=?
        AND status IN ('pending','failed') AND kind IN ('task_amended',?)
        AND dedup_key NOT LIKE '%:old' AND dedup_key NOT LIKE '%:old_assignee'
        ORDER BY id DESC""",(tid,rid,actionable or "")).fetchall()
    if not rows:
        return False
    primary = next((row for row in rows if row["kind"]==actionable),rows[0])
    target = n if primary["id"]==n["id"] else dict(primary)
    for row in rows:
        if row["id"] != target["id"]:
            conn.execute("""UPDATE notifications SET status='cancelled',last_error='merged_into_current'
                            WHERE id=?""",(row["id"],))
    link = workflow.notification_link(conn,task,rid,target["kind"])
    if target["kind"] == "task_amended":
        line = "事项信息已更正，请按最新内容办理。"
        if actionable == "assign_todo":
            line = "事项信息已更正，请指定经办人。"
        elif actionable == "assigned":
            line = "事项信息已更正，请按最新要求填报。"
    else:
        line = ("事项信息已更正，请指定经办人。" if actionable=="assign_todo" else
                "事项信息已更正，您是当前经办人，请按最新要求填报。")
        if len(rows)==1 and target["link"]==link:
            # Keep the original assignment/transfer wording if its entire envelope is current.
            previous = target["content"].splitlines()
            if len(previous)==4 and workflow._msg(task,previous[1],link)==target["content"]:
                return True
    if workflow.waiting_department(task):
        line = "数智化工作组事项，请综合办公室指定经办部门。"
    _refresh_content(conn,target,task,line,link)
    return target is n


def delivery_block(conn):
    """Read from the same database as the current queue transaction."""
    if conn.execute("SELECT 1 FROM app_settings WHERE key='org_visibility_hold'").fetchone():
        return "通讯录遗漏管理员，请核对企微可见范围并重新同步后再发送消息。"
    if not config.DEV_MODE and not workflow.list_active_admins(conn):
        return "当前没有可用管理员，请先恢复管理员授权并核对部门负责人。"
    return None


def dispatch_pending(conn, now: datetime | None = None, limit: int = 200) -> dict:
    """发送待发/失败待重试的消息。

    - 发送前复查事项状态：临期/逾期/周期提醒对应的任务若已销号则置为 cancelled（销号即停）；
    - 企业微信已配置：调用 wecom.send_text；未配置且为开发环境：写模拟消息日志；
    - 失败：attempts+1，记录 last_error，按 min(60*attempts, 1800) 秒退避重试。
    """
    from . import pilot
    pilot.deliver(conn)
    fixed_now = now
    now = now or now_bj()
    summary = {"sent": 0, "failed": 0, "cancelled": 0, "skipped": 0}
    # A directory change may also have committed while the reminder scan was running.
    reason = delivery_block(conn)
    if reason:
        return {**summary, "blocked":reason, "phase":"before_send"}
    rows = conn.execute(
        """SELECT id FROM notifications
           WHERE status IN ('pending', 'failed') AND (next_try_at IS NULL OR next_try_at <= ?)
           ORDER BY id LIMIT ?""",
        (to_iso(now), limit),
    ).fetchall()
    for r in rows:
        with db.tx(conn):
            # db.tx serializes with sync_org (BEGIN IMMEDIATE / PG advisory lock).
            # Keep that lock through this one send, releasing it between messages.
            reason = delivery_block(conn)
            if reason:
                summary.update(blocked=reason, phase="interrupted" if any(summary.values()) else "before_send")
                break
            n_row = conn.execute("SELECT * FROM notifications WHERE id = ?", (r["id"],)).fetchone()
            if not n_row:
                continue
            n = dict(n_row)
            if n["status"] not in ("pending", "failed"):
                summary["skipped"] += 1
                continue
            if not config.pilot_allowed(n["recipient_id"]):
                conn.execute("UPDATE notifications SET status='cancelled',last_error='outside_pilot' WHERE id=?", (n["id"],))
                summary["cancelled"] += 1
                continue
            if n["next_try_at"] and n["next_try_at"] > to_iso(now):
                summary["skipped"] += 1
                continue
            # 发送前复查状态：销号即停
            if n["kind"].startswith("remind_") and n["task_id"]:
                t = conn.execute("SELECT stage FROM tasks WHERE id = ?", (n["task_id"],)).fetchone()
                if not t or t["stage"] in ("closed", "cancelled"):
                    conn.execute(
                        "UPDATE notifications SET status = 'cancelled', last_error = ? WHERE id = ?",
                        ("task_cancelled" if t and t["stage"] == "cancelled" else "task_closed", n["id"]),
                    )
                    summary["cancelled"] += 1
                    continue
            if n["task_id"]:
                member = workflow.user_context(conn, n["recipient_id"])
                task = workflow._fetch_task_row(conn,n["task_id"])
                if task and n["kind"].startswith("remind_") and not _refresh_reminder(conn,n,task,now):
                    conn.execute("""UPDATE notifications SET status='cancelled',last_error='reminder_expired',
                                    dedup_key=dedup_key || ':expired:' || id WHERE id=?""", (n["id"],))
                    summary["cancelled"] += 1
                    continue
                if not member or not task or (not workflow.can_view_task(conn,member,task)
                        and n["kind"] != "task_amended"):
                    conn.execute("UPDATE notifications SET status='cancelled',last_error='access_changed' WHERE id=?", (n["id"],))
                    summary["cancelled"] += 1
                    continue
                if not _refresh_event(conn,n,task):
                    if conn.execute("""UPDATE notifications SET status='cancelled',last_error='event_expired'
                                       WHERE id=? AND status IN ('pending','failed')""",(n["id"],)).rowcount:
                        summary["cancelled"] += 1
                    else:
                        summary["skipped"] += 1
                    continue
            # Keep individual outbox records but deliver coinciding reasons in one call.
            batch=[n]
            if n["kind"]=="remind_regular" and n["task_id"]:
                paired=conn.execute("""SELECT * FROM notifications WHERE task_id=? AND recipient_id=?
                    AND kind='remind_upcoming' AND created_at=? AND status IN ('pending','failed')
                    AND (next_try_at IS NULL OR next_try_at<=?) ORDER BY id""",
                    (n["task_id"],n["recipient_id"],n["created_at"],to_iso(now))).fetchall()
                for row in paired:
                    alert=dict(row)
                    if _refresh_reminder(conn,alert,task,now):
                        batch.append(alert)
                        # Both rows have been refreshed using the current task title and due date.
                        line=alert["content"].rsplit("\n截止 ",1)[0].splitlines()[-1]
                        head,tail=n["content"].rsplit("\n截止 ",1)
                        n["content"]=head+"\n"+line+"\n截止 "+tail
                        break
            attempts = int(n["attempts"]) + 1
            try:
                if wecom.is_configured():
                    wecom.send_text(n["recipient_id"], n["content"])
                    status, err, provider = "sent", "", "wecom"
                elif config.DEV_MODE:
                    _mock_send(conn, n, now)
                    status, err, provider = "sent", "mock", "mock"
                else:
                    raise wecom.WecomNotConfigured("生产环境未配置企业微信应用，无法发送消息")
                stamp=to_iso(fixed_now or now_bj())
                for entry in batch:
                    conn.execute("""UPDATE notifications SET status=?,attempts=attempts+1,sent_at=?,last_error=?,
                        next_try_at=NULL WHERE id=?""",(status,stamp,err,entry["id"]))
                summary["sent"] += 1
            except wecom.WecomError as exc:
                delay = min(60 * attempts, 1800)
                next_try = to_iso(now + timedelta(seconds=delay))
                for entry in batch:
                    conn.execute("""UPDATE notifications SET status='failed',attempts=attempts+1,last_error=?,
                        next_try_at=? WHERE id=?""",(str(exc)[:500],next_try,entry["id"]))
                summary["failed"] += 1
    summary["provider"] = "wecom" if wecom.is_configured() else ("mock" if config.DEV_MODE else "none")
    return summary


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------

def flush_outbox():
    from .live import refresh
    conn = db.get_conn()
    try:
        refresh(conn)
        return dispatch_pending(conn)
    finally:
        conn.close()


def run_reminders(now: datetime | None = None) -> dict:
    """生成提醒 + 发送待发消息（含此前遗留的待发/失败消息）。"""
    fixed_now = now
    now = now or now_bj()
    conn = db.get_conn()
    try:
        if config.MDM_LIVE:
            from .live import refresh
            refresh(conn)
        reason = delivery_block(conn)
        if reason:
            return {"now":to_iso(now), "blocked":reason, "phase":"before_scan", "scanned":0,
                    "planned":0, "sent":0, "failed":0, "cancelled":0, "skipped":0}
        gen = generate_reminders(conn, now)
        disp = dispatch_pending(conn, fixed_now)
        return {"now": to_iso(now), **gen, **disp}
    finally:
        conn.close()


def run_sync_org() -> dict:
    conn = db.get_conn()
    try:
        res = wecom.sync_org(conn)
        return {"synced": True, **res}
    finally:
        conn.close()


def _main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.jobs", description="经营闭环定时任务")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_rem = sub.add_parser("reminders", help="生成提醒并发送待发消息")
    p_rem.add_argument("--now", default=None, help="模拟当前时间，ISO 8601（默认取当前北京时间）")
    sub.add_parser("sync-org", help="同步企业微信通讯录（需配置 WECOM_* 环境变量）")
    args = parser.parse_args(argv)
    db.init_db()
    if args.cmd == "reminders":
        result = run_reminders(_parse_now(args.now) if args.now else None)
        print(json.dumps(result, ensure_ascii=False))
        return 2 if result.get("blocked") else 0
    if args.cmd == "sync-org":
        try:
            result = run_sync_org()
            print(json.dumps(result, ensure_ascii=False))
            if not result["active_admins"]:
                print("没有可用管理员。请先授予管理员权限并核对各部门负责人，再启用定时任务。",file=sys.stderr)
            return 0
        except wecom.WecomError as exc:
            print(f"企微通讯录同步未完成：{exc}", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(_main())
