from datetime import timedelta

import pytest

from app import workflow as wf, jobs
from conftest import dt
from test_reporting import make, task, Q, WORK, LEAD, ADMIN, step, scan, _notes
from test_ninth_review import detail


def regular(conn,tid):
    return [n for n in _notes(conn,tid) if n["kind"]=="remind_regular" and n["status"]=="sent"]


@pytest.mark.parametrize("day",[1,4,7,10,15])
@pytest.mark.parametrize("cutoff",[7,12])
def test_43(conn,monkeypatch,day,cutoff):
    tid=make(conn,due=f"2027-01-{cutoff:02d}")
    scan(conn,dt(2027,1,5,9))
    assert len(regular(conn,tid))==2
    edit=dt(2027,1,6,9)
    monkeypatch.setattr(wf,"now_bj",lambda:edit)
    data=dict(task_id=tid,version=2,note="修改首催日",frequency=dict(Q,day=day))
    preview=wf.schedule_preview(conn,wf.user_context(conn,ADMIN),data)
    wf.change_frequency(conn,ADMIN,tid,data,edit)
    after=detail(conn,tid)
    assert preview["next_text"]==after["next_text"]
    assert ("8 日 09:00" in after["next_text"])==(cutoff==12)
    scan(conn,dt(2027,1,8,8,59))
    assert len(regular(conn,tid))==2
    for _ in range(2):
        scan(conn,dt(2027,1,8,9))
    follow=regular(conn,tid)[2:]
    if cutoff==12:
        assert sorted(n["recipient_id"] for n in follow)==sorted([LEAD,WORK])
        assert all("再次提醒" in n["content"] for n in follow)
    else:
        assert not follow


@pytest.mark.parametrize("rejected",[True,False])
@pytest.mark.parametrize("rule,start,months",[
    (Q,dt(2027,1,5,10),[(2027,4),(2027,7)]),
    (None,dt(2027,12,5,10),[(2028,1),(2028,2)]),
])
def test_44(conn,monkeypatch,rejected,rule,start,months):
    tid=make(conn,rule)
    step(conn,tid,WORK,"report",start,note="提交")
    if rejected:
        step(conn,tid,LEAD,"reject",start,note="退回")
    assert scan(conn,start)==(2 if rejected else 1)
    assert scan(conn,start+timedelta(hours=72))==(2 if rejected else 1)
    for y,m in months:
        for d in [5,8,10]:
            now=dt(y,m,d,10)
            monkeypatch.setattr(wf,"now_bj",lambda:now)
            assert scan(conn,now)==0
            msg=detail(conn,tid)["next_text"]
            assert ("上期仍待经办人补报" if rejected else "上期仍待负责人确认") in msg
            assert "自动提醒已结束" in msg and "下次计划催报" not in msg
    if rejected:
        step(conn,tid,WORK,"report",now,note="补齐")
    step(conn,tid,LEAD,"confirm_progress",now)
    assert scan(conn,now)==2
    assert scan(conn,now)==0


def test_45(conn,monkeypatch):
    tid=make(conn)
    start=dt(2027,1,5,10)
    monkeypatch.setattr(wf,"now_bj",lambda:start)
    step(conn,tid,WORK,"report",start,note="提交",notify=True)
    assert "排队中" in detail(conn,tid)["next_text"]
    def offline(*args):
        raise jobs.wecom.WecomError("offline")
    with monkeypatch.context() as p:
        p.setattr(jobs.wecom,"is_configured",lambda:True)
        p.setattr(jobs.wecom,"send_text",offline)
        for minute,retry in [(0,1),(1,3)]:
            assert scan(conn,start+timedelta(minutes=minute))==0
            msg=detail(conn,tid)["next_text"]
            assert "失败" in msg and f"10:0{retry}" in msg and "已提醒" not in msg
    sent=start+timedelta(minutes=3)
    assert scan(conn,sent)==1
    monkeypatch.setattr(wf,"now_bj",lambda:sent)
    assert "8 日 10:03" in detail(conn,tid)["next_text"]
    assert scan(conn,sent+timedelta(hours=72,seconds=-1))==0
    assert scan(conn,sent+timedelta(hours=72))==1
    step(conn,tid,LEAD,"confirm_progress",sent+timedelta(hours=73))
    assert scan(conn,sent+timedelta(hours=75))==0
