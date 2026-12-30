from datetime import date, timedelta
import pytest
from app import workflow as wf, jobs, signatures, board
from conftest import dt,login
from test_full_closure import build_task,step,upload_proof

NOW=dt(2026,11,19,12)
ADMIN="zhangwei"
LEAD="liqiang"
NEW="chenjie"


def test_actual_approver_after_handover(conn,client):
    tid=build_task(conn,"final_review",notify=True)
    conn.execute("INSERT INTO roles VALUES('liqiang','admin',0)")
    for uid in (NEW,LEAD,NEW):
        step(conn,tid,ADMIN,"reassign_reviewer",NOW,reviewer_id=uid,notify=True)
    row=wf.get_task_row_or_404(conn,tid)
    assert row["initial_approver"]==LEAD
    assert wf.final_reviewers(conn,row)==[ADMIN]
    login(client,LEAD)
    assert client.get(f"/tasks/{tid}/review").status_code==403
    assert "approve_final" not in wf.get_task_detail(conn,wf.user_context(conn,LEAD),tid)["allowed_actions"]
    assert jobs._refresh_event(conn,dict(kind="final_review_todo",recipient_id=LEAD),row) is False
    for action in ("approve_final","reject"):
        with pytest.raises(wf.AppError) as e:
            step(conn,tid,LEAD,action,NOW,note="禁止")
        assert e.value.status_code==403
    step(conn,tid,ADMIN,"reject",NOW,note="补件")
    fid=upload_proof(conn,tid,"wangfang")
    step(conn,tid,"wangfang","submit_close",NOW,note="重报",file_ids=[fid])
    step(conn,tid,NEW,"approve_dept",NOW)
    assert wf.get_task_row_or_404(conn,tid)["initial_approver"]==NEW
    assert step(conn,tid,LEAD,"approve_final",NOW)["stage"]=="closed"


def test_independent_reviewer_guard(conn,client):
    tid=build_task(conn,"final_review")
    conn.execute("INSERT INTO memberships VALUES('zhangwei',11,0)")
    with pytest.raises(wf.AppError) as e:
        step(conn,tid,ADMIN,"reassign_reviewer",NOW,reviewer_id=ADMIN)
    assert e.value.code=="NO_FINAL_REVIEWER"
    conn.execute("UPDATE tasks SET reviewer_id='zhangwei' WHERE id=?",(tid,))
    login(client,ADMIN)
    assert "缺少独立复核人" in client.get("/admin/config?tab=roles").text
    step(conn,tid,ADMIN,"reassign_reviewer",NOW,reviewer_id=NEW)
    assert step(conn,tid,ADMIN,"approve_final",NOW)["stage"]=="closed"


@pytest.mark.parametrize('count',[0,1,2])
def test_signature_handover(conn,client,count):
    tid=build_task(conn,"dept_review")
    ids=["wuqiang","xulei"]
    step(conn,tid,LEAD,"countersign",NOW,payload={"signer_ids":ids},note="请审核",notify=True)
    for uid in ids[:count]:
        step(conn,tid,uid,"sign",NOW,note="意见保留")
    conn.execute("UPDATE users SET active=0 WHERE userid='liqiang'")
    step(conn,tid,ADMIN,"reassign_reviewer",NOW,reviewer_id=NEW,notify=True)
    if count<2:
        conn.execute("UPDATE users SET active=0 WHERE userid='xulei'")
        login(client,ADMIN)
        assert "终止失效签批" in client.get("/admin/config?tab=roles").text
        with pytest.raises(wf.AppError):
            step(conn,tid,NEW,"end_unavailable_sign",NOW,note="无权处理")
        step(conn,tid,ADMIN,"end_unavailable_sign",NOW,note="离职",notify=True)
        if not count:
            with pytest.raises(wf.AppError):
                step(conn,tid,NEW,"approve_dept",NOW)
            step(conn,tid,ids[0],"sign",NOW,note="意见保留")
    assert len(signatures.participants(conn,tid))==max(1,count)
    step(conn,tid,NEW,"approve_dept",NOW)
    assert step(conn,tid,ADMIN,"approve_final",NOW)["stage"]=="closed"
    assert any(e["note"]=="意见保留" for e in wf.list_events(conn,tid))


def test_sync_continues(conn):
    a=build_task(conn,"pending_assign")
    b=build_task(conn,"working",assignee=NEW)
    c=build_task(conn,"dept_review")
    conn.execute("UPDATE memberships SET is_leader=CASE WHEN userid='chenjie' THEN 1 ELSE 0 END WHERE dept_id=11")
    for expected in ([a,c],[]):
        r=wf.sync_open_reviewers(conn,ADMIN)
        assert [t["id"] for t in r["updated"]]==expected
        assert r["skipped"][0]["id"]==b and r["skipped"][0]["reason"]=="SELF_REVIEW"


def test_early_close_drill(conn,client):
    tid=build_task(conn,"closed",due_on="2027-02-01")
    login(client,ADMIN)
    day=date(2026,11,20)
    totals=board.report(conn,{"label":"全公司","ids":None},day,None,"year")["totals"]
    assert (totals["closed_all"],totals["closed"],totals["in_progress"],totals["close_rate"])==(1,0,0,None)
    page=client.get("/board?as_of=2026-11-20").text
    assert "bucket=closed_all" in page and "经营闭环" in page
    ledger=client.get("/ledger?bucket=closed_all&period=year&as_of=2026-11-20").text
    assert wf.get_task_row_or_404(conn,tid)["code"] in ledger


@pytest.mark.parametrize("stage,target", [("pending_assign",LEAD),("working","wangfang"),
                                          ("progress_review",LEAD),("dept_review",LEAD)])
def test_single_nudge(conn,client,stage,target):
    tid=build_task(conn,stage)
    version=wf.get_task_row_or_404(conn,tid)["version"]
    login(client,ADMIN)
    assert f'data-nudge="{tid}"' in client.get(f"/tasks/{tid}").text
    assert wf.nudge(conn,tid,ADMIN,version,NOW)["queued"]
    assert not wf.nudge(conn,tid,ADMIN,version,NOW)["queued"]
    jobs.dispatch_pending(conn,NOW)
    rows=conn.execute("SELECT * FROM notifications WHERE task_id=? AND kind='manual_nudge'",(tid,)).fetchall()
    assert [(r["recipient_id"],r["status"]) for r in rows]==[(target,"sent")]
    assert not wf.nudge(conn,tid,ADMIN,version,NOW)["queued"]
    login(client,target)
    assert client.post(f"/api/v1/tasks/{tid}/nudge",json={"version":version}).status_code==403


def test_expire_nudge(conn,client):
    tid=build_task(conn,"working")
    version=wf.get_task_row_or_404(conn,tid)["version"]
    wf.nudge(conn,tid,ADMIN,version,NOW)
    step(conn,tid,"wangfang","report",NOW,note="待确认")
    jobs.dispatch_pending(conn,NOW)
    assert conn.execute("SELECT status FROM notifications WHERE task_id=? AND kind='manual_nudge'",(tid,)).fetchone()["status"]=="cancelled"
    login(client,ADMIN)
    assert client.post(f"/api/v1/tasks/{tid}/nudge",json={"version":version}).status_code==409


@pytest.mark.parametrize("delay", [0,290,360])
def test_nudge_success_window(conn,monkeypatch,delay):
    tid=build_task(conn,"working")
    def click(seconds):
        version=wf.get_task_row_or_404(conn,tid)["version"]
        return wf.nudge(conn,tid,ADMIN,version,NOW+timedelta(seconds=seconds))
    assert "王芳（经办人）" in click(0)["message"]
    if delay==360:
        def fail(*args):
            raise jobs.wecom.WecomError("offline")
        with monkeypatch.context() as patch:
            patch.setattr(jobs.wecom,"is_configured",lambda:True)
            patch.setattr(jobs.wecom,"send_text",fail)
            for seconds in (0,60,180):
                assert jobs.dispatch_pending(conn,NOW+timedelta(seconds=seconds))["failed"]==1
            assert not click(359)["queued"]
    sent=NOW+timedelta(seconds=delay)
    assert jobs.dispatch_pending(conn,sent)["sent"]==1
    assert not click(delay+1)["queued"]
    step(conn,tid,ADMIN,"amend",sent+timedelta(seconds=2),payload={"due_on":"2026-11-30"},note="延期验收")
    assert not click(delay+299)["queued"]
    assert click(delay+300)["queued"]


def test_nudge_new_turn(conn):
    tid=build_task(conn,"working")
    def click():
        return wf.nudge(conn,tid,ADMIN,wf.get_task_row_or_404(conn,tid)["version"],NOW)
    assert click()["queued"]
    jobs.dispatch_pending(conn,NOW)
    step(conn,tid,"wangfang","report",NOW,note="已完成阶段工作")
    assert "部门负责人" in click()["message"]
    step(conn,tid,LEAD,"confirm_progress",NOW,note="继续推进")
    assert click()["queued"]


def test_nudge_paused_or_empty(conn,client):
    tid=build_task(conn,"pending_assign")
    login(client,ADMIN)
    version=wf.get_task_row_or_404(conn,tid)["version"]
    button=f'data-nudge="{tid}"'
    url=f"/tasks/{tid}"
    assert button in client.get(url).text
    conn.execute("INSERT INTO app_settings(key,value) VALUES ('org_visibility_hold','1')")
    page=client.get(url).text
    assert button not in page and "通讯录遗漏管理员" in page
    conn.execute("DELETE FROM app_settings WHERE key='org_visibility_hold'")
    assert button in client.get(url).text
    conn.execute("DELETE FROM memberships WHERE dept_id=11 AND userid<>?",(LEAD,))
    for path in (url,"/ledger"):
        page=client.get(path).text
        assert button not in page and "暂无可指派人员" in page and "roles#transfers" in page
    assert client.post("/api/v1"+url+"/nudge",json={"version":version}).status_code==409
    assert not conn.execute("SELECT 1 FROM notifications WHERE kind='manual_nudge'").fetchone()


def test_nudge_concurrent_and_provider_clock(conn,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from app import db

    tid=build_task(conn,"working")
    version=wf.get_task_row_or_404(conn,tid)["version"]
    barrier=Barrier(2)
    def click(_):
        other=db.get_conn()
        try:
            barrier.wait(timeout=10)
            return wf.nudge(other,tid,ADMIN,version,NOW)["queued"]
        finally:
            other.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(click,range(2)))==[False,True]

    clock=[NOW]
    def acknowledge(rid,body):
        assert rid=="wangfang"
        clock[0]+=timedelta(seconds=290)
    monkeypatch.setattr(jobs,"now_bj",lambda:clock[0])
    monkeypatch.setattr(jobs.wecom,"is_configured",lambda:True)
    monkeypatch.setattr(jobs.wecom,"send_text",acknowledge)
    assert jobs.dispatch_pending(conn)["sent"]==1
    assert not wf.nudge(conn,tid,ADMIN,version,NOW+timedelta(seconds=301))["queued"]
    assert wf.nudge(conn,tid,ADMIN,version,NOW+timedelta(seconds=590))["queued"]
