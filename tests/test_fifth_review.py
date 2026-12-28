"""2dc0cd5 independent review. No network providers or production data."""
from contextlib import contextmanager

import pytest

from app import config, db, jobs, wecom, workflow as wf
from conftest import dt, login
from test_full_closure import build_task, step
from test_reminders import _notes
from test_review_regressions import ADMIN, ITEM, WORKER

NOW = dt(2026,11,16,11)


@pytest.mark.parametrize("stop_after",[0,1])
@pytest.mark.parametrize("cause",["visibility","admins"])
def test_24_scan_and_per_message_gate(conn,monkeypatch,stop_after,cause):
    for title in ["甲","乙","丙","丁","戊"]:
        wf.create_task(conn,ADMIN,dict(ITEM,title=title,helper_dept_ids=[],due_on="2027-02-14"),now=NOW)
    last = _notes(conn)[-1]["id"]
    conn.execute("""UPDATE notifications SET status='failed',attempts=2,next_try_at=?,last_error='retry'
                    WHERE id=?""",(NOW.isoformat(),last))
    before = _notes(conn)
    calls=[]
    monkeypatch.setattr(config,"DEV_MODE",False)
    monkeypatch.setattr(wecom,"is_configured",lambda:True)
    monkeypatch.setattr(wecom,"send_text",lambda rid,body:calls.append((rid,body)))
    original=db.tx
    def pause():
        with original(conn):
            if cause=="visibility":
                conn.execute("INSERT INTO app_settings(key,value) VALUES ('org_visibility_hold','1')")
            else:
                conn.execute("UPDATE users SET active=0 WHERE userid=?",(ADMIN,))
    triggered=[]
    @contextmanager
    def interleave(connection,*args,**kw):
        with original(connection,*args,**kw):
            yield
        if not triggered and len(calls)==stop_after:
            triggered.append(True)
            pause()
    with monkeypatch.context() as ctx:
        ctx.setattr(db,"tx",interleave)
        result=jobs.run_reminders(NOW)
    assert result["blocked"] and result["scanned"]==5 and result["planned"]==0
    assert result["phase"]==("interrupted" if stop_after else "before_send")
    assert result["sent"]==len(calls)==stop_after
    assert jobs.run_reminders(NOW)["phase"]=="before_scan"
    assert jobs.dispatch_pending(conn,NOW)["blocked"]
    assert _notes(conn)[stop_after:]==before[stop_after:]
    conn.execute("DELETE FROM app_settings WHERE key='org_visibility_hold'")
    conn.execute("UPDATE users SET active=1 WHERE userid=?",(ADMIN,))
    assert jobs.run_reminders(NOW)["sent"]==5-stop_after
    assert jobs.run_reminders(NOW)["sent"]==0
    assert len(set(calls))==len(calls)==5
    assert _notes(conn)[-1]["attempts"]==3


def test_25_blocked_page_and_response(conn,client):
    login(client,ADMIN)
    url="/admin/config?tab=notifications"
    conn.execute("INSERT INTO app_settings(key,value) VALUES ('org_visibility_hold','1')")
    response=client.post("/api/v1/jobs/reminders")
    result=response.json()
    assert result["phase"]=="before_scan" and result["blocked"]
    assert all(result[k]==0 for k in ("sent","failed","cancelled","skipped","planned","scanned"))
    assert result["blocked"] in client.get(url).text
    conn.execute("DELETE FROM app_settings WHERE key='org_visibility_hold'")
    assert not client.get(url).context["delivery_block"]
    assert not client.post("/api/v1/jobs/reminders").json().get("blocked")


@pytest.mark.parametrize("stage,action",[
    ("dept_review","reject"),("final_review","reject"),
    ("progress_review","reject"),("progress_review","confirm_progress")])
@pytest.mark.parametrize("legacy",[False,True])
def test_26_superseded_feedback_is_history_only(conn,client,stage,action,legacy):
    tid=build_task(conn,stage)
    actor=ADMIN if stage=="final_review" else "liqiang"
    step(conn,tid,actor,action,NOW,notify=True,note="请补甲项目验收单")
    old=_notes(conn,tid)[0]
    step(conn,tid,ADMIN,"amend",NOW,notify=True,payload={"title":"乙项目付款"})
    assert _notes(conn,tid)[0]["status"]=="cancelled"
    if legacy:
        conn.execute("UPDATE notifications SET status='failed',attempts=2,last_error='retry' WHERE id=?",(old["id"],))
    jobs.dispatch_pending(conn,NOW)
    notes=_notes(conn,tid)
    assert notes[0]["status"]=="cancelled" and not notes[0]["sent_at"]
    sent=[n for n in notes if n["status"]=="sent" and n["recipient_id"]==WORKER]
    assert len(sent)==1 and "乙项目付款" in sent[0]["content"] and sent[0]["link"].endswith("mode=progress")
    user=wf.user_context(conn,WORKER)
    current=wf.get_task_detail(conn,user,tid)
    assert any(e["action"]==action for e in current["events"])
    assert not current["latest_reject"] and current["fill_mode"]=="progress"
    home=wf.home_data(conn,user,today=NOW.date())
    assert not home["rejects"] and home["todo"][0]["my_action"]["label"]=="填报进度"
    login(client,WORKER)
    detail=client.get(f"/tasks/{tid}").text
    assert "请补甲项目验收单" in detail and "变更前" in detail
    for path in ["/",f"/tasks/{tid}/fill"]:
        page=client.get(path)
        assert page.status_code==200 and "请补甲项目验收单" not in page.text


@pytest.mark.parametrize("amend",[{"due_on":"2026-11-30"},{"title":"闭环测试事宜","correction_only":True}])
def test_26_same_round_rejection_still_actionable(conn,amend):
    tid=build_task(conn,"dept_review")
    step(conn,tid,"liqiang","reject",NOW,notify=True,note="请补证明")
    step(conn,tid,ADMIN,"amend",NOW,payload=amend,notify=False,note="同一项目")
    jobs.dispatch_pending(conn,NOW)
    msg=_notes(conn,tid)[0]
    assert msg["status"]=="sent" and msg["link"].endswith("mode=close")
    assert "请补证明" in msg["content"] and (amend.get("title") or amend.get("due_on")) in msg["content"]
    assert wf.home_data(conn,wf.user_context(conn,WORKER),today=NOW.date())["rejects"][0]["id"]==tid
