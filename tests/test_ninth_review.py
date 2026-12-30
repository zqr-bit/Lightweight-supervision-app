"""R9: keep calendar, actual delivery, and correction history in agreement."""
from datetime import timedelta

import pytest

from app import jobs, workflow as wf
from conftest import dt
from test_reporting import ADMIN, LEAD, WORK, Q, make, scan, step, task, _notes


def detail(conn,tid):
    return wf.get_task_detail(conn,wf.user_context(conn,ADMIN),tid)["schedule"]


@pytest.mark.parametrize("rule,year,month,previous,current",[
    (Q,2027,4,"2027年第1季度","2027年第2季度"),
    (Q,2028,1,"2027年第4季度","2028年第1季度"),
    (None,2027,2,"2027-01","2027-02"),
])
@pytest.mark.parametrize("day",[6,9])
def test_39(conn,rule,year,month,previous,current,day):
    tid=make(conn,rule)
    start=dt(year,month,1)
    step(conn,tid,WORK,"report",start-timedelta(days=1),note="原期")
    step(conn,tid,LEAD,"reject",start,note="补充")
    assert scan(conn,dt(year,month,5,9))==2
    if day==9:
        assert scan(conn,dt(year,month,8,9))==2
    for n in _notes(conn,tid):
        assert previous in n["content"] and "补报" in n["content"]
        assert previous+":return:" in n["dedup_key"] and current not in n["dedup_key"]
    now=dt(year,month,day,9)
    step(conn,tid,WORK,"report",now,note="已补齐")
    step(conn,tid,LEAD,"confirm_progress",now)
    assert scan(conn,now)==2
    assert scan(conn,now+timedelta(minutes=5))==0
    notes=_notes(conn,tid)[-2:]
    assert {n["recipient_id"] for n in notes}=={LEAD,WORK}
    for n in notes:
        assert current in n["content"] and "再次提醒" not in n["content"]
        assert current+":first:" in n["dedup_key"]
    assert scan(conn,now+timedelta(days=2))==0
    assert scan(conn,now+timedelta(days=3))==2


def test_40(conn,monkeypatch):
    tid=make(conn)
    now=dt(2027,1,8,8,59)
    def send(rid,text):
        if rid==LEAD:
            raise jobs.wecom.WecomError("offline")
    with monkeypatch.context() as p:
        p.setattr(jobs.wecom,"is_configured",lambda:True)
        p.setattr(jobs.wecom,"send_text",send)
        assert scan(conn,now)==1
        assert scan(conn,dt(2027,1,8,9))==0
    assert scan(conn,dt(2027,1,8,10))==1
    monkeypatch.setattr(wf,"now_bj",lambda:dt(2027,1,8,11))
    assert "11 日 08:59" in detail(conn,tid)["next_text"]
    assert scan(conn,now+timedelta(hours=72,seconds=-1))==0
    assert scan(conn,now+timedelta(hours=72))==1
    assert _notes(conn,tid)[-1]["recipient_id"]==WORK
    monkeypatch.setattr(wf,"now_bj",lambda:dt(2027,1,11,9))
    assert "11 日 10:00" in detail(conn,tid)["next_text"]
    assert scan(conn,dt(2027,1,11,10))==1
    assert _notes(conn,tid)[-1]["recipient_id"]==LEAD
    assert scan(conn,dt(2027,1,15,10))==0


@pytest.mark.parametrize("state",["none","first","both","confirmed"])
def test_41(conn,monkeypatch,state):
    tid=make(conn)
    if state!="none":
        assert scan(conn,dt(2027,1,5,9))==2
    if state=="both":
        assert scan(conn,dt(2027,1,8,9))==2
    if state=="confirmed":
        step(conn,tid,WORK,"report",dt(2027,1,6),note="已报")
        step(conn,tid,LEAD,"confirm_progress",dt(2027,1,6))
    now=dt(2027,1,7 if state=="first" else 9,9)
    monkeypatch.setattr(wf,"now_bj",lambda:now)
    data=dict(task_id=tid,version=task(conn,tid)["version"],frequency=dict(Q,day=15),note="改日期")
    preview=wf.schedule_preview(conn,wf.user_context(conn,ADMIN),data)
    wf.change_frequency(conn,ADMIN,tid,data,now)
    saved=detail(conn,tid)
    expected={"none":"1 月 15 日","first":"1 月 8 日"}.get(state,"4 月 15 日")
    assert expected in saved["next_text"]==preview["next_text"]
    if state=="both":
        assert "本期已提醒" in saved["hint"]
    if state=="first":
        assert scan(conn,dt(2027,1,8,9))==2
    for day in (15,18):
        assert scan(conn,dt(2027,1,day,9))==(2 if state=="none" else 0)
    assert scan(conn,dt(2027,4,15,9))==2


@pytest.mark.parametrize("rule,y,m,d,due,why",[
    (dict(period="monthly",day=31),2027,1,31,"2028-12-31","期末"),
    (dict(period="monthly",day=31),2027,2,28,"2028-12-31","期末"),
    (dict(period="monthly",day=31),2028,2,29,"2028-12-31","期末"),
    (dict(Q,quarter_month=3,day=31),2027,3,31,"2028-12-31","期末"),
    (dict(period="yearly",month=12,day=31),2027,12,31,"2028-12-31","期末"),
    (Q,2027,1,5,"2027-01-07","截止日"),
    (Q,2027,1,5,"2027-01-08",""),
])
def test_42(conn,monkeypatch,rule,y,m,d,due,why):
    when=dt(y,m,d,9)
    before=when-timedelta(days=1)
    monkeypatch.setattr(wf,"now_bj",lambda:before)
    preview=wf.schedule_preview(conn,wf.user_context(conn,ADMIN),dict(type_id=3,due_on=due,frequency=rule))
    tid=make(conn,rule,before,due)
    for view in [preview,detail(conn,tid)]:
        if why:
            assert why+"不足 3 天，仅提醒一次" in view["hint"]
        else:
            assert "首催发送成功满 3 天" in view["hint"]
    scan(conn,when)
    scan(conn,when+timedelta(days=3))
    notes=[n for n in _notes(conn,tid) if n["kind"]=="remind_regular" and n["status"]=="sent"]
    assert len(notes)==(2 if why else 4)


def test_daily_a02(conn):
    ids=[make(conn,r) for r in [None,Q,dict(period="yearly",month=6,day=5),dict(period="deadline")]]
    now=dt(2027,1,4,9,3)
    dates={tid:[] for tid in ids}
    while now<=dt(2027,7,31,9,3):
        if scan(conn,now):
            for tid in ids:
                notes=[n for n in _notes(conn,tid) if n["sent_at"]==now.isoformat()]
                if notes:
                    assert {n["recipient_id"] for n in notes}=={WORK,LEAD}
                    assert len(notes)==2 and now.day==5
                    dates[tid].append(now.month)
                    step(conn,tid,WORK,"report",now,note="已完成")
                    step(conn,tid,LEAD,"confirm_progress",now)
        now+=timedelta(days=1)
    assert list(dates.values())==[list(range(1,8)),[1,4,7],[6],[]]


def test_40_recovery_too_close_to_quarter_end(conn):
    make(conn)
    assert scan(conn,dt(2027,3,30,9))==2
    assert scan(conn,dt(2027,4,2,9))==0
    assert scan(conn,dt(2027,4,5,9))==2
