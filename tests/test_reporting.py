"""DB-34..38. Controlled Beijing clock, no external message delivery."""
import csv
import os
from datetime import timedelta
from pathlib import Path

import pytest
from app import board, jobs, db, config, schedules, workflow as wf
from conftest import dt, login
from test_full_closure import step, build_task
from test_reminders import _notes

JAN=dt(2027,1,4,9)
ADMIN="zhangwei"
LEAD="liqiang"
WORK="wangfang"
Q=dict(period="quarterly",quarter_month=1,day=5)
Y=dict(period="yearly",month=6,day=5)
END=dict(period="deadline")
BASE=dict(type_id=3,title="专项计划",source="例会",occurred_on="2027-01-04",due_on="2028-12-31",owner_dept_id=11)


def make(conn,freq=Q,when=JAN,due="2028-12-31"):
    tid=wf.create_task(conn,ADMIN,dict(BASE,frequency=freq,due_on=due),now=when,notify=False)["id"]
    step(conn,tid,LEAD,"assign",when,assignee_id=WORK)
    return tid


def scan(conn,when):
    jobs.generate_reminders(conn,when)
    return jobs.dispatch_pending(conn,when)["sent"]


def task(conn,tid):
    return wf.get_task_row_or_404(conn,tid)


def test_a02_calendar(conn):
    count=conn.execute("SELECT count(*) n FROM task_types").fetchone()["n"]
    items=[dict(BASE,title=name,frequency=f) for name,f in zip("甲乙丙丁",(None,Q,Y,END))]
    res=wf.create_tasks_batch(conn,ADMIN,items,JAN,False,"four")
    assert wf.create_tasks_batch(conn,ADMIN,items,JAN,False,"four")==res
    ids=[t["id"] for t in res["items"]]
    for tid in ids:
        step(conn,tid,LEAD,"assign",JAN,assignee_id=WORK)
        assert task(conn,tid)["type_name"]=="年度专项"
    assert conn.execute("SELECT count(*) n FROM task_types").fetchone()["n"]==count
    report=board.report(conn,{"label":"全公司","ids":None},JAN.date(),None,"all",3)
    assert report["totals"]["in_progress"]==4
    records=[]
    for month in range(1,8):
        expected=1+(month in (1,4,7))+(month==6)
        assert scan(conn,dt(2027,month,5,8,59))==0
        now=dt(2027,month,5,9,3)
        assert scan(conn,now)==2*expected
        assert scan(conn,now+timedelta(minutes=5))==0
        for tid in ids:
            notes=[n for n in _notes(conn,tid) if n["sent_at"]==now.isoformat()]
            if not notes:
                continue
            assert {n["recipient_id"] for n in notes}=={LEAD,WORK}
            r=wf.reminder_rule(task(conn,tid))
            period=schedules.period(r,now.date(),JAN)
            assert all(period in n["content"] for n in notes)
            step(conn,tid,WORK,"report",now,note="阶段完成")
            step(conn,tid,LEAD,"confirm_progress",now)
            assert wf.monthly_confirmed(conn,task(conn,tid),now.date())
            for n in notes:
                records.append([task(conn,tid)["title"],period,now.replace(minute=0).isoformat(),
                                n["sent_at"],n["recipient_id"],"已确认，8 日无追催"])
        assert scan(conn,dt(2027,month,8,9,5))==0
    assert [len(_notes(conn,tid)) for tid in ids]==[14,6,2,0]
    if os.getenv("REPORT_OUT"):
        with (Path(os.environ["REPORT_OUT"])/("A02-"+config.DB_BACKEND+".csv")).open("w",encoding="utf-8-sig",newline="") as f:
            w=csv.writer(f)
            w.writerow(["事项","报告期","计划时间","模拟发送时间","接收账号","停催验证"])
            w.writerows(records)


def test_a01_a03_frozen(conn,client):
    a=make(conn,None)
    b=make(conn)
    wf.update_task_type(conn,ADMIN,3,dict(reminder_json=dict(period="monthly",day=12,time="10:30")))
    login(client,ADMIN)
    result=client.post("/api/v1/reminder-preview",json=dict(type_id=3,due_on="2032-01-01")).json()
    assert "每月 12 日 10:30" in result["default_label"] and "10:30" in result["next_text"]
    c=make(conn,None)
    assert [wf.reminder_rule(task(conn,x))["day"] for x in [a,b,c]]==[5,5,12]
    wf.change_frequency(conn,ADMIN,b,dict(frequency=None,version=2,note="恢复默认"),JAN)
    assert scan(conn,dt(2027,1,5,9))==2
    assert scan(conn,dt(2027,1,12,10,30))==6
    assert wf.reminder_rule(task(conn,a))["day"]==5
    assert wf.reminder_rule(task(conn,b))["day"]==12
    assert "恢复默认" in wf.list_events(conn,b)[-1]["note"]


def test_a04_a05(conn):
    tid=make(conn)
    assert scan(conn,dt(2027,1,5,9))==2
    step(conn,tid,WORK,"report",dt(2027,1,6),note="一季度")
    assert scan(conn,dt(2027,1,8,9))==1
    assert _notes(conn,tid)[-1]["recipient_id"]==LEAD
    step(conn,tid,LEAD,"confirm_progress",dt(2027,2,1))
    assert scan(conn,dt(2027,3,8,9))==0
    assert scan(conn,dt(2027,4,5,9))==2
    step(conn,tid,WORK,"report",dt(2027,10,20),note="四季度")
    step(conn,tid,LEAD,"reject",dt(2028,1,2),note="补齐证明")
    step(conn,tid,WORK,"report",dt(2028,1,3),note="补齐")
    step(conn,tid,LEAD,"confirm_progress",dt(2028,1,4))
    assert [e["period_label"] for e in wf.list_events(conn,tid)[-4:]]==["2027年第4季度"]*4
    assert scan(conn,dt(2028,1,5,9))==2


def test_a06(conn):
    leap=wf.validate_reminder(dict(period="yearly",month=2,day=29,time="09:00"))
    assert schedules.slot(leap,JAN,JAN,True)==dt(2027,2,28,9)
    assert schedules.slot(leap,JAN,dt(2027,3,1),True)==dt(2028,2,29,9)
    assert schedules.slot(dict(Q,quarter_month=3,day=31,time="09:00"),JAN,dt(2027,4,1),True)==dt(2027,6,30,9)
    assert "无下一次" in schedules.describe(leap,leap,JAN,dt(2027,2,1).date())["next_text"]
    late=make(conn,None,dt(2027,1,6))
    tid=make(conn,None)
    assert scan(conn,dt(2027,1,9,9))==2
    assert not _notes(conn,late) and all("再次提醒" not in n["content"] for n in _notes(conn,tid))
    assert scan(conn,dt(2027,2,5,9))==4


def test_a07_merge(conn,monkeypatch):
    tid=make(conn,None,due="2027-01-12")
    end=make(conn,END,due="2027-01-12")
    sent=[]
    monkeypatch.setattr(jobs,"_mock_send",lambda c,n,t:sent.append(n["content"]))
    assert scan(conn,dt(2027,1,5,9))==4
    assert sum("临期预警" in s and "2027-01 " in s for s in sent)==2
    assert len(_notes(conn,tid))==4 and len(_notes(conn,end))==2
    assert scan(conn,dt(2027,1,5,10))==0
    assert scan(conn,dt(2027,1,15,9))==4
    assert all(n["kind"]!="remind_regular" for n in _notes(conn,end))


@pytest.mark.parametrize("uid",[ADMIN,"liuyang",LEAD,WORK,"fengjun"])
def test_a11(conn,client,uid):
    tid=make(conn)
    login(client,uid)
    assert client.post("/api/v1/reminder-preview",json={"type_id":3}).status_code==(200 if uid in [ADMIN,"liuyang"] else 403)
    assert client.post(f"/api/v1/tasks/{tid}/frequency",json=dict(frequency=END,note="只交成果",version=2)).status_code==(200 if uid==ADMIN else 403)
    assert client.put("/api/v1/task-types/3",json={"name":"年度专项"}).status_code==(200 if uid==ADMIN else 403)
    assert client.post("/api/v1/tasks",json=dict(BASE,frequency=Y)).status_code==(201 if uid in [ADMIN,"liuyang"] else 403)
    assert client.get("/admin/config").status_code==(200 if uid==ADMIN else 403)


def test_a12_upgrade(conn,client):
    login(client,ADMIN)
    tid=make(conn,None)
    closed=build_task(conn,"closed")
    assert scan(conn,dt(2027,1,5,9))==2
    state=board.report(conn,{"label":"全公司","ids":None},JAN.date(),None,"all")
    draft=dict(userid=ADMIN,body=dict(items=[dict(BASE,frequency=Y)],revision="a"*32))
    assert client.post("/api/v1/drafts/new",json=draft).status_code==200
    conn.execute("DROP TABLE report_periods")
    conn.execute("DROP TABLE task_schedules")
    def readback():
        return [[dict(r) for r in conn.execute("SELECT * FROM "+t+" ORDER BY 1")] for t in
                ("tasks","notifications","events","task_history","files","editor_drafts")]
    before=readback()
    db.init_db()
    db.init_db()
    assert before==readback()
    assert state==board.report(conn,{"label":"全公司","ids":None},JAN.date(),None,"all")
    assert len(client.get("/ledger").context["items"])==2
    assert task(conn,tid)["schedule_source"]=="迁移时默认"
    assert task(conn,closed)["stage"]=="closed"
    assert scan(conn,dt(2027,1,5,10))==0


def test_a08_stale_tab_replay(conn,client):
    login(client,ADMIN)
    items=[dict(BASE,title="季报",frequency=Q,enabled=True),dict(BASE,title="只交成果",frequency=END,enabled=False)]
    draft=dict(userid=ADMIN,body=dict(items=items,revision="b"*32,pending="reporting"))
    assert client.post("/api/v1/drafts/new",json=draft).status_code==200
    stale=dict(userid=ADMIN,body=dict(items=[],revision="c"*32))
    assert client.post("/api/v1/drafts/new",json=stale).status_code==409
    payload=dict(items=items[:1],request_id="reporting")
    first=client.post("/api/v1/tasks/batch",json=payload)
    assert first.status_code==201
    assert client.post("/api/v1/tasks/batch",json=payload).json()==first.json()
    restored=client.get("/tasks/new").context["draft"]["items"]
    assert restored==items[1:]
    assert client.post("/api/v1/tasks/batch",json=dict(items=restored,request_id="next")).status_code==201
    assert [wf.reminder_rule(task(conn,i))["period"] for i in (1,2)]==["quarterly","deadline"]


def test_change_during_review(conn):
    tid=make(conn)
    step(conn,tid,WORK,"report",dt(2027,1,22),note="一季度")
    wf.change_frequency(conn,ADMIN,tid,dict(frequency=Y,version=3,note="转为年度"),dt(2027,2,1))
    step(conn,tid,LEAD,"confirm_progress",dt(2027,2,2))
    assert wf.list_events(conn,tid)[-1]["period_label"]=="2027年第1季度"
    assert scan(conn,dt(2027,4,5,9))==0
    assert scan(conn,dt(2027,6,5,9))==2


def test_early_confirm_quarterly_return(conn):
    tid=make(conn)
    step(conn,tid,WORK,"report",JAN,note="提前完成")
    step(conn,tid,LEAD,"confirm_progress",JAN)
    assert scan(conn,dt(2027,1,5,9))==scan(conn,dt(2027,1,8,9))==0
    assert scan(conn,dt(2027,4,5,9))==2
    step(conn,tid,WORK,"report",dt(2027,4,5,10),note="草稿")
    step(conn,tid,LEAD,"reject",dt(2027,4,5,11),note="重填")
    assert scan(conn,dt(2027,4,5,12))==2
    assert "退回补报" in _notes(conn,tid)[-1]["content"]


def test_failed_merge_recheck(conn,monkeypatch):
    tid=make(conn,due="2027-01-12")
    def offline(*args):
        raise jobs.wecom.WecomError("offline")
    with monkeypatch.context() as patch:
        patch.setattr(jobs.wecom,"is_configured",lambda:True)
        patch.setattr(jobs.wecom,"send_text",offline)
        assert scan(conn,dt(2027,1,5,9))==0
        assert {n["status"] for n in _notes(conn,tid)}=={"failed"}
    step(conn,tid,ADMIN,"amend",dt(2027,1,5,10),note="延期",payload={"due_on":"2027-03-01"})
    sent=[]
    monkeypatch.setattr(jobs,"_mock_send",lambda c,n,t:sent.append(n["content"]))
    assert scan(conn,dt(2027,1,5,11))==2
    assert all("临期预警" not in line and "2027-03-01" in line for line in sent)
