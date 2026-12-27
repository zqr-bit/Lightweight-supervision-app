"""c5615f0 复验场景。只用临时库和模拟通知。"""
import pytest

from app import drafts, jobs, rounds, workflow as wf
from conftest import dt, login
from test_full_closure import build_task, step, upload_proof
from test_reminders import _task, _notes
from test_review_regressions import ADMIN, ITEM, NOW, WORKER
from test_second_review import save_close

FINANCE = "工程管理部主办，财务资产部协办。组织设备验收。"


@pytest.mark.parametrize("text,checked,expected", [
    (FINANCE, [12], [13]),
    ("财务资产部协办。", [], [13]),
    ("工程管理部主办，电力营销部、财务资产部协办。", [12], [12,13]),
    ("工程管理部主办，无需协办。", [12], []),
    ("工程管理部主办，组织验收。", [12], []),
])
def test_19_conflict_blocks_batch_and_single(conn,client,text,checked,expected):
    login(client,ADMIN)
    item = dict(ITEM,description=text,helper_dept_ids=checked,had_helper_text=True)
    response = client.post("/api/v1/tasks/batch",json=dict(items=[ITEM,item]))
    assert response.status_code == 422
    error = response.json()
    assert error["code"]=="HELPER_MISMATCH" and error["item_index"]==1 and error["matched_helpers"]==expected
    assert client.post("/api/v1/minutes/check-helpers",json=dict(description=text)).json()["matched_helpers"]==expected
    with pytest.raises(wf.AppError, match="协办"):
        wf.create_task(conn,ADMIN,item)
    assert not _notes(conn) and not conn.execute("SELECT id FROM tasks").fetchone()


@pytest.mark.parametrize("choice,ids,recipient,label",[
    ("keep",[12],"zhaomin","保留当前选择"),("description",[13],"wuqiang","按描述更新")])
def test_19_manual_choice_is_scoped_and_audited(conn,choice,ids,recipient,label):
    decision = dict(choice=choice,description=FINANCE,matched_ids=[13],selected_ids=ids)
    item = dict(ITEM,description=FINANCE,helper_dept_ids=ids,helper_resolution=decision)
    for change in [dict(description=FINANCE+"重新核对",helper_dept_ids=[]),dict(helper_dept_ids=[])]:
        with pytest.raises(wf.AppError):
            wf.create_task(conn,ADMIN,{**item,**change})
    tid = wf.create_task(conn,ADMIN,item)["id"]
    assert [n["recipient_id"] for n in _notes(conn,tid) if n["kind"]=="helper_notice"]==[recipient]
    assert label in wf.list_events(conn,tid)[0]["note"]


@pytest.mark.parametrize("kind,day",[("remind_upcoming",3),("remind_overdue",6)])
def test_20_restart_discards_old_alerts(conn,kind,day):
    tid=_task(conn,due="2027-01-05")
    jobs.generate_reminders(conn,dt(2027,1,day,9))
    conn.execute("UPDATE notifications SET status='failed' WHERE kind=? AND recipient_id=?",(kind,WORKER))
    step(conn,tid,ADMIN,"amend",dt(2027,1,day,10),payload=dict(title="乙项目"))
    now=dt(2027,1,day,11)
    jobs.generate_reminders(conn,now)
    jobs.dispatch_pending(conn,now)
    assert jobs.generate_reminders(conn,now)["planned"]==0
    alerts=[n for n in _notes(conn,tid) if n["kind"]==kind]
    assert len([n for n in alerts if n["status"]=="cancelled"])==2
    sent=[n for n in alerts if n["status"]=="sent"]
    assert sorted(n["recipient_id"] for n in sent)==["liqiang",WORKER]
    assert all("乙项目" in n["content"] and "周例会" not in n["content"] for n in sent)


@pytest.mark.parametrize("report,scan",[((2027,1,31),(2027,2,5)),((2026,12,31),(2027,1,5)),((2027,1,3),(2027,1,5))])
def test_21_show_report_period_not_scan_month(conn,report,scan):
    tid=_task(conn,type_id=3,due="2027-12-31")
    step(conn,tid,WORKER,"report",dt(*report),note="进度")
    now=dt(*scan,10)
    jobs.generate_reminders(conn,now)
    jobs.dispatch_pending(conn,now)
    sent=[n for n in _notes(conn,tid) if n["status"]=="sent"]
    assert len(sent)==1 and sent[0]["recipient_id"]=="liqiang"
    assert f"{dt(*report):%Y-%m} 阶段报告" in sent[0]["content"] and f"{dt(*report):%Y-%m-%d}" in sent[0]["content"]
    step(conn,tid,"liqiang","confirm_progress",now)
    expected=2 if report[:2]!=scan[:2] else 0
    assert jobs.generate_reminders(conn,now)["planned"]==expected
    assert all(f"{now:%Y-%m}" in n["content"] for n in _notes(conn,tid) if n["status"]=="pending")


@pytest.mark.parametrize("middle",[False,True])
def test_22_history_across_multiple_changes(conn,client,middle):
    tid=build_task(conn,"working")
    old=upload_proof(conn,tid,WORKER)
    save_close(conn,tid,"a","甲草稿",[old])
    step(conn,tid,ADMIN,"amend",NOW,payload=dict(title="乙项目"))
    if middle:
        drafts.save(conn,wf.user_context(conn,WORKER),f"fill-{tid}-close",dict(userid=WORKER,
            body=dict(revision="b"*32,round_id=rounds.boundary(conn,tid),note="乙草稿")))
    step(conn,tid,ADMIN,"amend",NOW,payload=dict(title="丙项目"))
    login(client,WORKER)
    url=f"/tasks/{tid}/fill?mode=close"
    page=client.get(url)
    assert not page.context["draft"] and "甲草稿" in page.text
    if middle:
        assert page.text.index("乙草稿") < page.text.index("甲草稿")
    with pytest.raises(wf.AppError):
        step(conn,tid,WORKER,"submit_close",NOW,note="旧证明",file_ids=[old])
    conn.execute("UPDATE editor_drafts SET updated_at='2000-01-01' WHERE userid=?",(WORKER,))
    assert "甲草稿" not in client.get(url).text


def test_20_delayed_alert_delivery_rechecks_content_and_window(conn):
    tid=_task(conn,due="2027-01-05")
    jobs.generate_reminders(conn,dt(2027,1,3,9))
    conn.execute("""UPDATE notifications SET status='failed',content='旧标题',link='/old'
                    WHERE kind='remind_upcoming'""")
    step(conn,tid,WORKER,"report",dt(2027,1,4,10),note="阶段进展")
    jobs.dispatch_pending(conn,dt(2027,1,5,12))
    sent=[n for n in _notes(conn,tid) if n["kind"]=="remind_upcoming" and n["status"]=="sent"]
    assert len(sent)==2 and all("今天到期" in n["content"] and "周例会" in n["content"] for n in sent)
    assert next(n["link"] for n in sent if n["recipient_id"]=="liqiang").endswith("/review")
    jobs.generate_reminders(conn,dt(2027,1,6,10))
    jobs.dispatch_pending(conn,dt(2027,1,7,10))
    assert all(n["status"]=="cancelled" for n in _notes(conn,tid) if n["kind"]=="remind_overdue")


def test_20_reassign_keeps_original_reason(conn):
    tid=_task(conn,due="2027-01-05")
    jobs.generate_reminders(conn,dt(2027,1,3,9))
    now=dt(2027,1,3,10)
    step(conn,tid,ADMIN,"amend",now,payload=dict(assignee_id="chenjie"))
    jobs.generate_reminders(conn,now)
    jobs.dispatch_pending(conn,now)
    alerts=[n for n in _notes(conn,tid) if n["kind"]=="remind_upcoming"]
    assert next(n["last_error"] for n in alerts if n["recipient_id"]==WORKER)=="recipient_changed"
    assert sorted(n["recipient_id"] for n in alerts if n["status"]=="sent")==["chenjie","liqiang"]


def test_22_new_worker_cannot_view_anothers_draft(conn,client):
    tid=build_task(conn,"working")
    save_close(conn,tid,"a","我的个人草稿",[upload_proof(conn,tid,WORKER)])
    step(conn,tid,ADMIN,"amend",NOW,payload=dict(assignee_id="chenjie"))
    login(client,"chenjie")
    page=client.get(f"/tasks/{tid}/fill?mode=close")
    assert page.status_code==200 and not page.context["draft_history"] and "我的个人草稿" not in page.text


def test_20_upgrade_reuses_sent_slot_and_revalidates_legacy_retry(conn):
    tid=_task(conn,due="2027-01-05")
    step(conn,tid,ADMIN,"amend",dt(2027,1,3,8),payload=dict(title="乙项目"))
    jobs.generate_reminders(conn,dt(2027,1,3,9))
    for rid,status in [("liqiang","sent"),(WORKER,"failed")]:
        conn.execute("""UPDATE notifications SET status=?,dedup_key=?,content='原项目'
            WHERE kind='remind_upcoming' AND task_id=? AND recipient_id=?""",
            (status,f"rem:{tid}:upcoming:{rid}:2027-01-05",tid,rid))
    now=dt(2027,1,3,11)
    assert jobs.generate_reminders(conn,now)["planned"]==0
    jobs.dispatch_pending(conn,now)
    alerts=[n for n in _notes(conn,tid) if n["kind"]=="remind_upcoming"]
    assert len(alerts)==2 and all(n["status"]=="sent" for n in alerts)
    assert next(n["content"] for n in alerts if n["recipient_id"]=="liqiang")=="原项目"
    assert "乙项目" in next(n["content"] for n in alerts if n["recipient_id"]==WORKER)
