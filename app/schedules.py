"""Calendar schedules. Report ownership is captured at submission, not approval."""
import calendar
import json
from datetime import date, timedelta
from .timeutil import at, parse_iso, to_iso, now_bj
from . import rounds


def effective(base, override):
    from .workflow import validate_reminder, AppError
    if override is None:
        return validate_reminder(base)
    fields = {"period","weekday","day","time","quarter_month","month","every_days"}
    if not isinstance(override,dict) or set(override)-fields or not override.get("period"):
        raise AppError(422,"INVALID_FREQUENCY","请核对本单催报频率")
    rule = {k:v for k,v in base.items() if k not in fields or k=="time"}
    return validate_reminder({**rule, **override})


def label(r):
    p,t = r["period"],r["time"]
    if p=="deadline":
        return "仅到期提醒"
    if p=="weekly":
        return "每周"+"一二三四五六日"[r["weekday"]-1]+" "+t
    if p=="interval":
        return f"每 {r['every_days']} 天 {t}"
    if p=="quarterly":
        months="、".join(str(m) for m in range(r["quarter_month"],13,3))
        prefix=f"每季度 · 每年 {months} 月"
    elif p=="yearly":
        prefix=f"每年 {r['month']} 月"
    else:
        prefix="每月"
    return f"{prefix} {r['day']} 日 {t}"


def period(r, day, anchor):
    p = r["period"]
    if p=="weekly":
        y,w,_=day.isocalendar()
        return f"{y}-W{w:02d}"
    if p=="quarterly":
        return f"{day.year}年第{(day.month-1)//3+1}季度"
    if p=="yearly":
        return f"{day.year}年度"
    if p=="interval":
        return str(day-timedelta(days=(day-anchor.date()).days%r["every_days"]))
    if p=="deadline":
        return "阶段进展"
    return day.strftime("%Y-%m")


def slot(r, anchor, now, forward=False):
    """Next inclusive or latest elapsed slot. Short months use their last day."""
    p,t=r["period"],r["time"]
    if p=="deadline":
        return None
    if forward:
        now=max(anchor,now)
    d=now.date()
    if p in ("weekly","interval"):
        step=7 if p=="weekly" else r["every_days"]
        start=(d-timedelta(days=d.isoweekday()-r["weekday"]) if p=="weekly"
               else anchor.date()+timedelta(days=step))
        if p=="interval" and d<start:
            return at(start,t) if forward else None
        s=at(d-timedelta(days=(d-start).days%step),t)
        if s>now and not forward:
            s-=timedelta(days=step)
        if s<now and forward:
            s+=timedelta(days=step)
        if p=="interval" and s.date()<start:
            return None
    else:
        step={"monthly":1,"quarterly":3,"yearly":12}[p]
        pos={"monthly":1,"quarterly":r.get("quarter_month"),"yearly":r.get("month")}[p]
        idx=d.year*12+(d.month-1)//step*step+pos-1
        def build(n):
            year,m=divmod(n,12)
            return at(date(year,m+1,min(r["day"],calendar.monthrange(year,m+1)[1])),t)
        s=build(idx)
        if forward and s<now:
            s=build(idx+step)
        elif not forward and s>now:
            s=build(idx-step)
    return s if s>=anchor else None


def anchor(task):
    return parse_iso(task.get("schedule_start") or task["created_at"])


def upgrade(conn):
    stamp=to_iso(now_bj())
    conn.execute("""INSERT INTO task_schedules(task_id,rule_json,source,effective_at,anchor_at)
        SELECT t.id,tt.reminder_json,'迁移时默认',?,t.created_at FROM tasks t
        JOIN task_types tt ON tt.id=t.type_id
        WHERE NOT EXISTS(SELECT 1 FROM task_schedules s WHERE s.task_id=t.id)""",(stamp,))


def freeze(conn,tid,rule,source,now):
    stamp=to_iso(now)
    conn.execute("""INSERT INTO task_schedules(task_id,rule_json,source,effective_at,anchor_at)
        VALUES(?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET rule_json=excluded.rule_json,
        source=excluded.source,effective_at=excluded.effective_at,anchor_at=excluded.anchor_at""",
        (tid,json.dumps(rule),source,stamp,stamp))


def last_report(conn,task):
    return conn.execute("""SELECT e.id,e.created_at,e.actor_id,p.period_label FROM events e
        LEFT JOIN report_periods p ON p.event_id=e.id WHERE e.task_id=? AND e.action='report'
        AND e.id>? ORDER BY e.id DESC LIMIT 1""",(task["id"],rounds.boundary(conn,task["id"]))).fetchone()


def report_label(conn,task,r):
    row=last_report(conn,task)
    if row:
        return row["period_label"] or period(r,parse_iso(row["created_at"]).date(),anchor(task))
    return ""


def record(conn,task,r,eid,action,now):
    if action not in ("report","confirm_progress","reject") or (action=="reject" and task["stage"]!="progress_review"):
        return
    if action=="report":
        last=conn.execute("""SELECT e.action,p.period_label FROM events e LEFT JOIN report_periods p ON p.event_id=e.id
          WHERE e.task_id=? AND e.id<? AND e.id>? AND e.action IN ('report','reject','confirm_progress','submit_close','transfer')
          ORDER BY e.id DESC LIMIT 1""",(task["id"],eid,rounds.boundary(conn,task["id"]))).fetchone()
        value=(last["period_label"] if last and last["action"]=="reject" else None) or period(r,now.date(),anchor(task))
    else:
        value=report_label(conn,task,r)
    conn.execute("INSERT INTO report_periods(event_id,period_label) VALUES(?,?)",(eid,value))


FOLLOW_DELAY = timedelta(days=3)


def report_stage(task):
    return task["stage"] in ("working", "progress_review") and not task.get("sign_pending")


def report_identity(conn, task, r, cycle):
    """Keep normal historical keys. Each rejection/new review has its own purpose."""
    if task["stage"] == "progress_review":
        report = last_report(conn, task)
        if report:
            return report_label(conn, task, r), f"review:{report['id']}"
    last = conn.execute("""SELECT e.id,e.action,p.period_label FROM events e
        JOIN report_periods p ON p.event_id=e.id WHERE e.task_id=? AND e.id>?
        ORDER BY e.id DESC LIMIT 1""", (task["id"], rounds.boundary(conn,task["id"]))).fetchone()
    if last and last["action"] == "reject":
        return last["period_label"], f"return:{last['id']}"
    return cycle, ""


def follow_reason(r, when, start, due):
    follow = when + FOLLOW_DELAY
    if due and follow.date() > due:
        return "本次距截止日不足 3 天，仅提醒一次。"
    if period(r, follow.date(), start) != period(r, when.date(), start):
        return "本次距期末不足 3 天，仅提醒一次。"
    return ""


def cycle_slot(r, task, now):
    """Include a future or newly past date in this period to find an existing first send."""
    start = anchor(task)
    # Use a calendar anchor here. A new day can predate creation or exceed the
    # deadline while a valid follow-up from a previous successful send is due.
    original = now.replace(year=now.year-1, month=1, day=1)
    for forward in (False, True):
        candidate = slot(r, original if r["period"]!="interval" else start, now, forward)
        if candidate and period(r,candidate.date(),start)==period(r,now.date(),start):
            return candidate
    return None


def report_plan(conn, task, r, scheduled, rid, states=None):
    """One shared decision for preview, generation and the final pre-send check."""
    start = anchor(task)
    cycle = period(r,scheduled.date(),start)
    actual, purpose = report_identity(conn,task,r,cycle)
    prefix = f"rem:{task['id']}:monthly:{actual}"
    if purpose:
        prefix += ":" + purpose
    suffix = f"{task['stage']}:{rid}"
    first = f"{prefix}:first:{suffix}"
    follow = f"{prefix}:follow:{suffix}"
    def history():
        return {row["dedup_key"]:row for row in conn.execute(
            """SELECT dedup_key,status,sent_at,content,next_try_at FROM notifications
               WHERE dedup_key IN (?,?)""",(first,follow))}
    records = history()
    # R8 could write a prior-period correction into the new period's slot.
    # Do not rewrite the audit trail or let that old correction block the new report.
    if not purpose and any("（退回补报）" in row["content"] for row in records.values()):
        first,follow = first+":new",follow+":new"
        records = history()
    sent = records.get(first)
    second = records.get(follow)
    def queued(row):
        if not row or row["status"] not in ("pending","failed"):
            return False
        if states is not None:
            states.append((row["status"],row["next_try_at"]))
        return True
    queued(second or sent)
    if second and second["status"]=="sent":
        return None
    # A delivered request to confirm this report replaces its automatic first notice.
    # A queued request must never start a follow-up clock.
    if not sent and purpose.startswith("review:"):
        sent = conn.execute("""SELECT n.status,n.sent_at,n.next_try_at FROM notifications n JOIN events e
            ON e.task_id=n.task_id AND n.dedup_key='evt:' || e.id || ':' || n.kind || ':' || n.recipient_id
            WHERE n.task_id=? AND n.recipient_id=? AND e.id>=?
            AND n.kind IN ('progress_todo','reviewer_reassigned')
            AND n.status IN ('pending','failed','sent') ORDER BY n.id DESC LIMIT 1""",
            (task["id"],rid,int(purpose.split(":")[1]))).fetchone()
        if queued(sent):
            return None
    if sent and sent["status"]=="sent" and sent["sent_at"]:
        success = parse_iso(sent["sent_at"])
        if follow_reason(r,success,start,date.fromisoformat(task["due_on"])):
            return None
        when = success+FOLLOW_DELAY
        if period(r,when.date(),start)!=cycle:
            return None
        return when,follow,actual,purpose,True
    if scheduled < start or scheduled.date()>date.fromisoformat(task["due_on"]):
        return None
    return scheduled,first,actual,purpose,False


def next_report(conn, task, r, now, due, done):
    from . import jobs
    start = anchor(task)
    current = period(r,now.date(),start)
    candidate = cycle_slot(r,task,now)
    info = ""
    states = []
    if candidate and not done:
        plans = []
        for rid in jobs._regular_recipients(task,[]):
            if not task.get("reviewer_active",1) and rid==task["reviewer_id"]:
                continue
            plan=report_plan(conn,task,r,candidate,rid,states)
            if plan:
                plans.append(plan)
        if states:
            retries = [stamp for status,stamp in states if status=="failed" and stamp]
            message = "提醒排队中，发送成功后计算追催时间。"
            if any(status=="failed" for status,_ in states):
                message = "提醒发送失败，待自动重试。"
                if retries:
                    message += f"计划重试 {parse_iso(min(retries)):%Y-%m-%d %H:%M:%S}（北京时间）。"
            return None,message,False
        if plans:
            when,_,_,_,follow=min(plans,key=lambda p:p[0])
            if follow:
                info="本期已首催，按各收件人发送成功时间分别计算追催。"
            return when,info,follow
        actual,purpose=report_identity(conn,task,r,current)
        if purpose and (candidate>=start or actual!=current):
            actor="负责人确认" if purpose.startswith("review:") else "经办人补报"
            prefix="上期" if actual!=current else "本期"
            return None,f"{prefix}仍待{actor}，本轮自动提醒已结束。可使用「催办」，处理后系统会核对当前有效期。",False
        if candidate>=start:
            info="本期已提醒，不再重复催报。"
    if done:
        info="本期已确认。"
    upcoming=slot(r,start,now,True)
    if upcoming and period(r,upcoming.date(),start)==current:
        upcoming=slot(r,start,upcoming+timedelta(seconds=1),True)
    return upcoming,info,False


def describe(r,base,now,due=None,task=None,conn=None):
    start=anchor(task) if task else now
    next_slot=slot(r,start,now,True)
    hint=""
    following=False
    show_policy=True
    status=""
    overdue_slot=False
    if task:
        from . import workflow as wf
        current=period(r,now.date(),start)
        pending=task["stage"]=="progress_review"
        done=wf.monthly_confirmed(conn,task,now.date())
        last=conn.execute("""SELECT e.action,p.period_label FROM events e JOIN report_periods p ON p.event_id=e.id
            WHERE e.task_id=? AND e.id>? ORDER BY e.id DESC LIMIT 1""",
            (task["id"],rounds.boundary(conn,task["id"]))).fetchone()
        returned=last and last["action"]=="reject" and task["stage"]=="working"
        status=((report_label(conn,task,r)+" · 待确认") if pending else
                (last["period_label"]+" · 已退回待补报") if returned else
                (current+" · 已确认" if done else current+" · 未报"))
        if task["stage"] not in ("working","progress_review"):
            status={"pending_assign":"待指派","dept_review":"待部门审核","final_review":"待战略复核"}.get(task["stage"],"")
            hint="本环节仅提醒当前办理人。"
        from . import jobs
        if not report_stage(task):
            show_policy=False
        if show_policy and r.get("annual_followup") and r["period"]!="deadline":
            next_slot,hint,following=next_report(conn,task,r,now,due,done)
            overdue_slot=bool(next_slot and next_slot<now)
        else:
            latest=jobs._current_slot(conn,task,r,now)
            if done and next_slot and period(r,next_slot.date(),start)==current:
                next_slot=slot(r,start,next_slot+timedelta(seconds=1),True)
            if latest:
                recipients=jobs._regular_recipients(task,wf.final_reviewers(conn,task))
                if task.get("sign_pending"):
                    from . import signatures
                    recipients=signatures.pending(conn,task["id"])
                for recipient in recipients:
                    plan=jobs._regular_plan(conn,task,r,now,latest,recipient)
                    if plan and not conn.execute("SELECT 1 FROM notifications WHERE dedup_key=?",(plan[1],)).fetchone():
                        overdue_slot=True
                        next_slot=latest
                        break
    if show_policy and next_slot and (not due or next_slot.date()<=due):
        if hint and not following:
            hint+="所列日期为下期计划。"
        elif r.get("annual_followup") and not following:
            hint=follow_reason(r,max(now,next_slot),start,due) or "未完成报送时，首催发送成功满 3 天后再提醒一次。"
        if not hint or following or not task:
            hint+="本期确认后停止本期催报。"
    if r.get("day",1)>28:
        hint+="短月取当月最后一天。"
    if r["period"]=="deadline":
        hint="不进行周期催报，保留临期、逾期及流程通知。"
        if not task or task["stage"]!="progress_review":
            status=""
    if task and task["stage"] in ("closed","cancelled"):
        text="事项已结束，停止提醒"
        status=hint=""
    elif r["period"]=="deadline":
        text="无定期催报"
    elif not next_slot and hint:
        text,hint=hint,""
    elif not next_slot or (due and next_slot.date()>due):
        text="截止前无下一次定期催报"
    else:
        text=f"下次计划催报 {next_slot.year} 年 {next_slot.month} 月 {next_slot.day} 日 {next_slot:%H:%M}（北京时间）"
    if overdue_slot and next_slot and now>next_slot:
        text+= " · 已到计划时间，待扫描核对"
    if not task and not due:
        text+=" · 请补充截止日期以核对计划"
    alerts=f"提前 {r['lead_days']} 天预警，逾期每 {r['overdue_every_days']} 天提醒，时间 {r['time']}。"
    if due:
        alerts+=f"临期计划 {due-timedelta(days=r['lead_days'])}，首次逾期计划 {due+timedelta(days=r['overdue_every_days'])}。"
    return dict(rule=r,default_rule=base,label=label(r),default_label=label(base),hint=hint,
                alerts=alerts,next_text=text,report_text=status,source=(task or {}).get("schedule_source") or "派发时默认")
